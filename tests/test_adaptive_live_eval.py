"""M15: prepared live evaluation for legacy vs adaptive, verified offline."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from terse.core.evaluation import UsageEvent

REPO = Path(__file__).resolve().parent.parent


def _load() -> Any:
    import sys

    spec = importlib.util.spec_from_file_location(
        "adaptive_live_eval", REPO / "benchmarks" / "adaptive_live_eval.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


EVAL = _load()


def _usage(arm: str, total_input: int = 100, outcome: str = "success", tag: str = "") -> UsageEvent:
    return UsageEvent(
        provider="opencode",
        request_id=f"r-{arm}{tag}",
        attempt_id=f"a-{arm}{tag}",
        input_tokens=total_input,
        output_tokens=20,
        cached_input_tokens=min(40, total_input),
        outcome=outcome,
    )


def _attempt(
    task: str, trial: int, arm: str, correct: bool, total_input: int = 100, outcome: str = "success"
) -> Any:
    return EVAL.Attempt(
        task_id=task,
        trial=trial,
        arm=arm,
        order=0,
        output="x",
        correct=correct,
        usage=_usage(arm, total_input, outcome, tag=f"-{task}-{trial}"),
    )


def test_arm_order_alternates_and_keeps_both_arms() -> None:
    first = [EVAL.arm_order(7, "task", trial) for trial in range(4)]
    assert all(set(order) == {"legacy", "adaptive"} for order in first)
    assert first[0] != first[1]
    assert first[0] == first[2]
    assert first == [EVAL.arm_order(7, "task", trial) for trial in range(4)]


def test_arm_options_only_toggle_renderer() -> None:
    config = EVAL.EvalConfig(model="m", workspace=Path("."))
    legacy = config.arm_options("legacy")
    adaptive = config.arm_options("adaptive")
    assert legacy["transport"] == adaptive["transport"] == "oneshot"
    assert legacy["adaptiveRendering"] is False
    assert adaptive["adaptiveRendering"] is True
    with pytest.raises(ValueError):
        config.arm_options("both")


def _record(
    path: str = "pkg/report.py",
    symbol: str = "render_report",
    line: int | None = None,
    numbers: tuple[tuple[str, Any], ...] = (),
) -> Any:
    return EVAL.ExpectedRecord(path=path, symbol=symbol, line=line, numbers=numbers)


def _rows(*rows: Any) -> str:
    return json.dumps({"rows": list(rows)})


def _vector_task() -> Any:
    return EVAL.Task(
        task_id="vector",
        prompt="p",
        records=(
            _record(
                line=12,
                numbers=(("value", EVAL.NumberToken("1e-400", "float")),),
            ),
        ),
    )


VECTORS = [
    '{"rows":[{"path":"pkg/report.py","symbol":"render_report","line":12,"value":1e-400}]}',
    '{"rows":[{"path":"pkg/report.py","symbol":"render_report","line":12,"value":"float:1e-400"}]}',
    '{"rows":[{"path":"pkg/report.py","symbol":"other","line":12,"value":1e-400},'
    '{"path":"pkg/wrong.py","symbol":"render_report","line":12,"value":1e-400}]}',
]


def test_official_vectors_only_the_first_passes() -> None:
    results = [EVAL.check_task(_vector_task(), text)[0] for text in VECTORS]
    assert results == [True, False, False]


def test_ordinary_strings_cannot_mimic_number_tokens() -> None:
    task = _vector_task()
    base = {"path": "pkg/report.py", "symbol": "render_report", "line": 12}
    assert EVAL.check_task(task, _rows({**base, "value": "int:1e-400"}))[0] is False
    assert EVAL.check_task(task, _rows({**base, "value": True}))[0] is False
    assert EVAL.check_task(task, _rows({**base, "value": None}))[0] is False


def test_path_and_symbol_must_share_a_record() -> None:
    task = EVAL.Task(
        task_id="attribution", prompt="p", records=(_record(path="pkg/a.py", symbol="helper"),)
    )
    assert EVAL.check_task(task, _rows({"path": "pkg/a.py", "symbol": "helper"}))[0] is True
    assert EVAL.check_task(task, _rows({"path": "pkg/a.py"}, {"symbol": "helper"}))[0] is False


def test_swapped_numbers_are_not_credited_by_membership() -> None:
    task = EVAL.Task(
        task_id="swap",
        prompt="p",
        records=(
            _record(path="a.py", symbol="alpha", numbers=(("n", EVAL.NumberToken("1", "int")),)),
            _record(path="b.py", symbol="beta", numbers=(("n", EVAL.NumberToken("2", "int")),)),
        ),
    )
    swapped = _rows(
        {"path": "a.py", "symbol": "alpha", "n": 2},
        {"path": "b.py", "symbol": "beta", "n": 1},
    )
    assert EVAL.check_task(task, swapped)[0] is False


def test_duplicate_rows_cannot_satisfy_two_expectations() -> None:
    task = EVAL.Task(
        task_id="dup", prompt="p", records=(_record(path="a.py"), _record(path="a.py"))
    )
    assert EVAL.check_task(task, _rows({"path": "a.py", "symbol": "render_report"}))[0] is False
    shared = _rows(
        {"path": "a.py", "symbol": "render_report"},
        {"path": "a.py", "symbol": "render_report"},
    )
    assert EVAL.check_task(task, shared)[0] is True


@pytest.mark.parametrize(
    ("token", "category", "accepted", "rejected"),
    [
        ("-0", "int", "-0", "0"),
        ("0", "int", "0", "-0"),
        ("1.20E+003", "float", "1.20E+003", "1200"),
        ("1200", "int", "1200", "1.20E+003"),
        ("1.234567890123456789", "float", "1.234567890123456789", "1.2345678901234567"),
        ("1e400", "float", "1e400", "1e-400"),
        ("9007199254740993", "int", "9007199254740993", "9007199254740992"),
    ],
)
def test_numeric_controls_keep_exact_lexemes(
    token: str, category: str, accepted: str, rejected: str
) -> None:
    task = EVAL.Task(
        task_id="n",
        prompt="p",
        records=(_record(numbers=(("value", EVAL.NumberToken(token, category)),)),),
    )
    good = f'{{"rows":[{{"path":"pkg/report.py","symbol":"render_report","value":{accepted}}}]}}'
    bad = f'{{"rows":[{{"path":"pkg/report.py","symbol":"render_report","value":{rejected}}}]}}'
    assert EVAL.check_task(task, good)[0] is True
    assert EVAL.check_task(task, bad)[0] is False


def test_response_contract_rejects_decoys_duplicates_and_ambiguity() -> None:
    task = _vector_task()
    valid = VECTORS[0]
    assert EVAL.check_task(task, valid + ' {"rows": []}')[0] is False  # trailing decoy
    assert EVAL.check_task(task, "```json\n" + valid + "\n```")[0] is False  # fencing
    duplicate = valid.replace('"value":1e-400', '"value":1e-400,"value":1e-400')
    assert EVAL.check_task(task, duplicate)[0] is False  # duplicate decoded key
    assert EVAL.check_task(task, valid.replace("1e-400", "NaN"))[0] is False
    assert EVAL.check_task(task, valid.replace("1e-400", "Infinity"))[0] is False
    deep = '{"rows": [' + "[" * 70 + "]" * 70 + "]}"
    assert EVAL.check_task(task, deep)[0] is False
    assert EVAL.check_task(task, "x" * (EVAL.MAX_RESPONSE_CHARS + 1))[0] is False
    extra = _rows(
        {"path": "pkg/report.py", "symbol": "render_report", "line": 12, "value": 1e-400, "pad": 1}
    )
    assert EVAL.check_task(task, extra)[0] is False


def test_unknown_contract_version_is_not_graded() -> None:
    task = EVAL.Task(task_id="t", prompt="p", response_contract="rows-v0")
    assert EVAL.check_task(task, _rows({"path": "a"})) == (False, {"contract": False})


def test_summary_counts_failures_in_denominator() -> None:
    attempts = [
        _attempt("t", 0, "adaptive", True, 100),
        _attempt("t", 1, "adaptive", False, 50),
        _attempt("t", 2, "adaptive", False, 30, outcome="failure"),
    ]
    summary = EVAL.summarize(attempts)
    assert summary["attempts"] == 3
    assert summary["accepted"] == 1
    assert summary["failed"] == 1
    assert summary["total_tokens"] == 240  # every attempt, kept
    assert summary["tokens_per_accepted"] == 240.0


def test_zero_accepted_is_undefined_never_zero() -> None:
    summary = EVAL.summarize([_attempt("t", 0, "adaptive", False)])
    assert summary["accepted"] == 0
    assert summary["tokens_per_accepted"] is None


def test_paired_analysis_reports_median_ci_and_regressions() -> None:
    attempts = []
    for trial, (legacy_in, adaptive_in) in enumerate(((100, 80), (100, 120), (100, 90))):
        attempts.append(_attempt("t", trial, "legacy", True, legacy_in))
        attempts.append(_attempt("t", trial, "adaptive", True, adaptive_in))
    report = EVAL.paired_analysis(attempts, seed=7)
    assert report["pairs"] == 3
    assert report["median_total_delta"] == -10
    assert report["adaptive_cheaper_pairs"] == 2
    assert report["regressed_pairs"] == 1
    assert report["median_total_delta_ci95"] is not None
    assert report["unmatched_or_missing"] == []


def test_dry_run_is_offline_and_detects_the_legacy_defect() -> None:
    config = EVAL.EvalConfig(model="", workspace=Path("."), trials=2, seed=7)
    report = EVAL.dry_run(config)
    assert report["live"] is False
    assert report["arms"]["legacy"]["accepted"] < report["arms"]["legacy"]["completed"]
    assert report["arms"]["adaptive"]["tokens_per_accepted"] is not None
    assert report["paired"]["pairs"] == 4
    assert "synthetic plumbing only" in report["note"]


def test_live_guard_refuses_without_authorization(capsys: Any) -> None:
    assert EVAL.live_authorized({}) is False
    assert EVAL.live_authorized({"TERSE_LIVE_EVAL": "1"}) is False
    assert EVAL.live_authorized({"TERSE_EVAL_MODEL": "m"}) is False
    assert EVAL.live_authorized({"TERSE_LIVE_EVAL": "1", "TERSE_EVAL_MODEL": "m"}) is True


def test_cli_dry_run_emits_json(capsys: Any) -> None:
    assert EVAL.main(["--dry-run", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["kind"] == "adaptive-live-eval"
    assert payload["config"]["transport"] == "oneshot"
    assert payload["evaluator"]["version"] == EVAL.EVALUATOR_VERSION


# -- M22: accounting, shared execution path and the guarded live route -------


def test_duplicate_streaming_snapshots_count_once() -> None:
    snapshot = EVAL.UsageEvent(
        provider="p", request_id="r", attempt_id="a", input_tokens=100, output_tokens=5
    )
    larger = EVAL.UsageEvent(
        provider="p", request_id="r", attempt_id="a", input_tokens=120, output_tokens=5
    )
    attempts = [
        EVAL.Attempt("t", 0, "adaptive", 0, "", True, snapshot),
        EVAL.Attempt("t", 0, "adaptive", 1, "", True, larger),
    ]
    summary = EVAL.summarize(attempts)
    assert summary["total_tokens"] == 125
    assert summary["duplicate_usage_events_removed"] == 1


def test_retries_are_billed_once_per_attempt() -> None:
    first = EVAL.UsageEvent(
        provider="p", request_id="r", attempt_id="1", input_tokens=100, outcome="failure"
    )
    retry = EVAL.UsageEvent(provider="p", request_id="r", attempt_id="2", input_tokens=80)
    attempts = [
        EVAL.Attempt("t", 0, "adaptive", 0, "", False, first),
        EVAL.Attempt("t", 0, "adaptive", 1, "", True, retry),
    ]
    summary = EVAL.summarize(attempts)
    assert summary["total_tokens"] == 180
    assert summary["failed"] == 1


def test_missing_usage_is_never_zero_and_coverage_is_shown() -> None:
    missing = EVAL.UsageEvent(
        provider="p", request_id="r1", attempt_id="a", provenance="unavailable"
    )
    alone = EVAL.summarize([EVAL.Attempt("t", 0, "adaptive", 0, "", False, missing)])
    assert alone["total_tokens"] is None
    assert alone["missing_usage"] == 1
    assert alone["usage_coverage"] == 0.0
    known = EVAL.UsageEvent(provider="p", request_id="r2", attempt_id="a", input_tokens=10)
    partial = EVAL.summarize(
        [
            EVAL.Attempt("t", 0, "adaptive", 0, "", False, missing),
            EVAL.Attempt("t", 1, "adaptive", 1, "", True, known),
        ]
    )
    assert partial["total_tokens"] == 10
    assert partial["usage_coverage"] == 0.5


def test_zero_accepted_keeps_cost_undefined() -> None:
    summary = EVAL.summarize([_attempt("t", 0, "adaptive", False)])
    assert summary["accepted"] == 0
    assert summary["tokens_per_accepted"] is None
    assert summary["accepted_attempted"] == 0.0


def test_token_accounting_separates_bytes_estimate_and_exact() -> None:
    text = "é" * 10  # 20 UTF-8 bytes
    unavailable = EVAL.token_accounting(text)
    assert unavailable["utf8_bytes"] == 20
    assert unavailable["approx_tokens"] == 5
    assert unavailable["approx_method"] == "bytes/4-estimate"
    assert unavailable["exact_tokens"] is None
    assert unavailable["exact_provenance"] == "unavailable"
    measured = EVAL.token_accounting(text, counter=lambda value: 7, tokenizer="test-tokenizer/1")
    assert measured["exact_tokens"] == 7
    assert measured["tokenizer"] == "test-tokenizer/1"
    assert measured["exact_provenance"] == "measured"


def test_bridge_options_exact_payload_and_noop_control() -> None:
    config = EVAL.EvalConfig(model="m", workspace=Path("/ws"))
    legacy = EVAL.bridge_options(config, "legacy")
    assert legacy == {
        "enabled": True,
        "snapshotOriginal": True,
        "timeoutMs": 15_000,
        "pythonCommand": sys.executable,
        "transport": "oneshot",
        "adaptiveRendering": False,
    }
    assert EVAL.bridge_options(config, "legacy") == legacy  # no-op control
    adaptive = EVAL.bridge_options(config, "adaptive")
    assert adaptive == {**legacy, "adaptiveRendering": True}


def test_execute_pairs_spy_sees_only_renderer_differ() -> None:
    config = EVAL.EvalConfig(model="m", workspace=Path("/ws"), trials=2, seed=7)
    tasks = [EVAL.Task(task_id="t", prompt="same prompt")]
    seen = []

    def transport(request: Any) -> tuple[str, Any]:
        seen.append(request)
        usage = EVAL.UsageEvent(
            provider="p", request_id=f"r{len(seen)}", attempt_id="a", input_tokens=1
        )
        return '{"rows": []}', usage

    EVAL.execute_pairs(config, tasks, transport)
    assert len(seen) == 4
    for trial in (0, 1):
        pair = [request for request in seen if request.trial == trial]
        assert {request.arm for request in pair} == {"legacy", "adaptive"}
        legacy = next(request for request in pair if request.arm == "legacy")
        adaptive = next(request for request in pair if request.arm == "adaptive")
        assert legacy.prompt == adaptive.prompt == "same prompt"
        assert legacy.options["adaptiveRendering"] is False
        assert adaptive.options["adaptiveRendering"] is True
        differing = {key for key in legacy.options if legacy.options[key] != adaptive.options[key]}
        assert differing == {"adaptiveRendering"}


def test_incomplete_pairs_are_reported_not_pooled() -> None:
    attempts = [_attempt("t", 0, "legacy", True), _attempt("t", 1, "adaptive", True)]
    report = EVAL.paired_analysis(attempts, seed=1)
    assert report["pairs"] == 0
    assert sorted(report["unmatched_or_missing"]) == ["t:0", "t:1"]


def test_live_refusal_happens_before_any_executor() -> None:
    config = EVAL.EvalConfig(model="m", workspace=Path("."))
    request = EVAL.ArmRequest(
        task=EVAL.Task(task_id="t", prompt="p"),
        trial=0,
        arm="legacy",
        order=0,
        config=config,
        options=EVAL.bridge_options(config, "legacy"),
        prompt="p",
    )
    calls: list[Any] = []
    with pytest.raises(RuntimeError, match="refusing live evaluation"):
        EVAL.live_transport(request, executor=lambda *a, **k: calls.append(a), env={})
    assert calls == []
    limits = {"TERSE_EVAL_MAX_TOKENS": "10", "TERSE_EVAL_MAX_WALL_SECONDS": "5"}
    assert EVAL.live_ready({"TERSE_LIVE_EVAL": "1", "TERSE_EVAL_MODEL": "m"})[0] is False
    assert EVAL.live_ready({"TERSE_LIVE_EVAL": "1", "TERSE_EVAL_MODEL": "m", **limits})[0] is True


def test_live_transport_writes_exact_arm_options(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n")
    config = EVAL.EvalConfig(model="m", workspace=root)
    env = {
        "TERSE_LIVE_EVAL": "1",
        "TERSE_EVAL_MODEL": "m",
        "TERSE_EVAL_MAX_TOKENS": "10",
        "TERSE_EVAL_MAX_WALL_SECONDS": "5",
    }
    observed = []
    observed_timeouts = []
    observed_commands = []

    def executor(
        command: Any,
        *,
        workspace: Path,
        home: Path,
        env_extra: Any = None,
        timeout: float | None = None,
    ) -> Any:
        payload = json.loads((workspace / "opencode.json").read_text())
        observed.append(payload["plugins"][0]["options"])
        observed_timeouts.append(timeout)
        observed_commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    for arm in ("legacy", "adaptive"):
        request = EVAL.ArmRequest(
            task=EVAL.Task(task_id="t", prompt="p"),
            trial=0,
            arm=arm,
            order=0,
            config=config,
            options=EVAL.bridge_options(config, arm),
            prompt="p",
            remaining_s=5.0,
        )
        output, usage = EVAL.live_transport(request, executor=executor, env=env, root=root)
        assert output == ""
        assert len(usage) == 1 and usage[0].provenance == "unavailable"
    assert observed_timeouts == [5.0, 5.0]
    for command in observed_commands:
        assert command[command.index("-m") + 1] == "m"
    legacy, adaptive = observed
    assert legacy["adaptiveRendering"] is False
    assert adaptive["adaptiveRendering"] is True
    assert {k: v for k, v in legacy.items() if k != "adaptiveRendering"} == {
        k: v for k, v in adaptive.items() if k != "adaptiveRendering"
    }


def test_load_tasks_reads_the_manifest(tmp_path: Path) -> None:
    manifest = tmp_path / "tasks.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "task_id": "t",
                    "prompt": "p",
                    "records": [
                        {
                            "path": "a.py",
                            "symbol": "s",
                            "line": 3,
                            "numbers": {"value": {"lexeme": "1e-400", "category": "float"}},
                        }
                    ],
                }
            ]
        )
    )
    tasks = EVAL.load_tasks(manifest)
    assert tasks[0].records[0].numbers[0][1] == EVAL.NumberToken("1e-400", "float")
    assert tasks[0].response_contract == EVAL.RESPONSE_CONTRACT


# -- M25-M32 audit: resources, accounting preservation and correctness ------


def _request(task: str = "t", trial: int = 0, arm: str = "legacy", **kw: Any) -> Any:
    config = EVAL.EvalConfig(model="m", workspace=Path("/ws"), trials=1, seed=7)
    return EVAL.ArmRequest(
        task=EVAL.Task(task_id=task, prompt="p"),
        trial=trial,
        arm=arm,
        order=0,
        config=config,
        options=EVAL.bridge_options(config, arm),
        prompt="p",
        **kw,
    )


def test_partial_usage_never_reports_full_tokens_per_accepted() -> None:
    known = EVAL.UsageEvent(provider="p", request_id="r1", attempt_id="a", input_tokens=100)
    missing = EVAL.UsageEvent(
        provider="p", request_id="r2", attempt_id="a", provenance="unavailable"
    )
    summary = EVAL.summarize(
        [
            EVAL.Attempt("t", 0, "adaptive", 0, "", True, known),
            EVAL.Attempt("t", 1, "adaptive", 1, "", True, missing),
        ]
    )
    assert summary["accepted"] == 2
    assert summary["total_tokens"] == 100  # known subtotal only
    assert summary["full_total_tokens"] is None
    assert summary["usage_coverage"] == 0.5
    assert summary["tokens_per_accepted"] is None  # never 50


def test_correctness_delta_survives_missing_cost() -> None:
    known = EVAL.UsageEvent(provider="p", request_id="r1", attempt_id="a", input_tokens=100)
    missing = EVAL.UsageEvent(
        provider="p", request_id="r2", attempt_id="a", provenance="unavailable"
    )
    report = EVAL.paired_analysis(
        [
            EVAL.Attempt("t", 0, "legacy", 0, "", True, known),
            EVAL.Attempt("t", 0, "adaptive", 1, "", False, missing),
        ],
        seed=1,
    )
    assert report["correctness_delta"] == -1
    assert report["median_total_delta"] is None
    assert report["pairs"] == 0


def test_retries_are_not_overwritten_in_paired_analysis() -> None:
    first = EVAL.UsageEvent(
        provider="p", request_id="r", attempt_id="1", input_tokens=100, outcome="failure"
    )
    retry = EVAL.UsageEvent(provider="p", request_id="r", attempt_id="2", input_tokens=80)
    legacy = EVAL.UsageEvent(provider="p", request_id="l", attempt_id="1", input_tokens=50)
    report = EVAL.paired_analysis(
        [
            EVAL.Attempt("t", 0, "adaptive", 0, "", False, first),
            EVAL.Attempt("t", 0, "adaptive", 1, "", True, retry),
            EVAL.Attempt("t", 0, "legacy", 1, "", True, legacy),
        ],
        seed=1,
    )
    assert report["pairs"] == 1
    assert report["median_total_delta"] == 130  # 100 + 80 - 50: both retries kept
    assert report["correctness_delta"] == 0  # terminal adaptive outcome is success


def test_model_resolution_rejects_missing_and_conflicting_models() -> None:
    with pytest.raises(ValueError):
        EVAL.resolve_model("", {})
    with pytest.raises(ValueError):
        EVAL.resolve_model("a", {"TERSE_EVAL_MODEL": "b"})
    assert EVAL.resolve_model("a", {}) == "a"
    assert EVAL.resolve_model("", {"TERSE_EVAL_MODEL": "b"}) == "b"
    assert EVAL.resolve_model("a", {"TERSE_EVAL_MODEL": "a"}) == "a"


def test_budget_refuses_before_dispatch_under_a_one_token_cap() -> None:
    calls: list[Any] = []
    ledger = EVAL.BudgetLedger(1)

    def transport(request: Any) -> Any:
        calls.append(request)
        return "", EVAL.UsageEvent(provider="p", request_id="r", attempt_id="a", input_tokens=1)

    with pytest.raises(EVAL.RunStopped):
        EVAL.execute_pairs(
            EVAL.EvalConfig(model="m", workspace=Path(".")),
            [EVAL.Task(task_id="t", prompt="p")],
            transport,
            budget=ledger,
            spend_bound=lambda request: 100,
        )
    assert calls == []


def test_budget_admits_exactly_at_cap() -> None:
    calls: list[Any] = []
    ledger = EVAL.BudgetLedger(200)

    def transport(request: Any) -> Any:
        calls.append(request)
        return "", EVAL.UsageEvent(provider="p", request_id="r", attempt_id="a", input_tokens=100)

    EVAL.execute_pairs(
        EVAL.EvalConfig(model="m", workspace=Path(".")),
        [EVAL.Task(task_id="t", prompt="p")],
        transport,
        budget=ledger,
        spend_bound=lambda request: 100,
    )
    assert len(calls) == 2  # both arms, each exactly at the remaining cap
    assert ledger.spent == 200
    assert ledger.remaining() == 0


def test_deadline_expiry_stops_later_dispatch_even_after_success() -> None:
    now = [0.0]
    deadline = EVAL.Deadline(10.0, clock=lambda: now[0])
    calls: list[Any] = []

    def transport(request: Any) -> Any:
        calls.append(request)
        now[0] += 11.0  # the in-flight call overruns the run deadline
        return "", EVAL.UsageEvent(provider="p", request_id="r", attempt_id="a", input_tokens=1)

    config = EVAL.EvalConfig(model="m", workspace=Path("."), trials=2)
    with pytest.raises(EVAL.RunStopped):
        EVAL.execute_pairs(
            config, [EVAL.Task(task_id="t", prompt="p")], transport, deadline=deadline
        )
    assert len(calls) == 1  # no later dispatch, even though the first result was correct


def test_remaining_time_is_passed_to_every_request() -> None:
    now = [0.0]
    deadline = EVAL.Deadline(10.0, clock=lambda: now[0])
    seen: list[float | None] = []

    def transport(request: Any) -> Any:
        seen.append(request.remaining_s)
        now[0] += 2.0
        return "", EVAL.UsageEvent(provider="p", request_id="r", attempt_id="a", input_tokens=1)

    EVAL.execute_pairs(
        EVAL.EvalConfig(model="m", workspace=Path("."), trials=2),
        [EVAL.Task(task_id="t", prompt="p")],
        transport,
        deadline=deadline,
    )
    assert seen == [10.0, 8.0, 6.0, 4.0]


def test_usage_from_stream_keeps_every_event_and_measured_total() -> None:
    total_only = EVAL.UsageEvent(provider="p", request_id="r1", attempt_id="a", total_tokens=100)
    disjoint = EVAL.UsageEvent(
        provider="p",
        request_id="r2",
        attempt_id="a",
        input_tokens=10,
        output_tokens=5,
        cached_input_tokens=7,
        cached_subset_of_input=False,
    )
    events = EVAL._usage_from_stream([total_only, disjoint], "run", complete=True)
    assert len(events) == 2
    assert events[0].total_tokens == 100
    assert events[1].cached_subset_of_input is False
    summary = EVAL.summarize([EVAL.Attempt("t", 0, "adaptive", 0, "", True, events)])
    assert summary["total_tokens"] == 122
    assert summary["usage_coverage"] == 1.0


def test_strict_live_spend_is_refused_when_the_agent_cannot_enforce_a_bound() -> None:
    supported, reason = EVAL.strict_spend_supported(EVAL.opencode_command("m", "p"))
    assert supported is False
    assert "hard" in reason and "soft" in reason


def test_invalid_limits_are_refused() -> None:
    for values in (
        {"TERSE_EVAL_MAX_TOKENS": "0", "TERSE_EVAL_MAX_WALL_SECONDS": "5"},
        {"TERSE_EVAL_MAX_TOKENS": "10", "TERSE_EVAL_MAX_WALL_SECONDS": "-1"},
        {"TERSE_EVAL_MAX_TOKENS": "x", "TERSE_EVAL_MAX_WALL_SECONDS": "5"},
        {"TERSE_EVAL_MAX_TOKENS": "10"},
    ):
        assert EVAL.live_limits(values) is None


def test_timeout_mid_call_stops_the_run() -> None:
    calls: list[Any] = []

    def transport(request: Any) -> Any:
        calls.append(request)
        raise subprocess.TimeoutExpired(cmd="opencode", timeout=1)

    with pytest.raises(EVAL.RunStopped, match="timed out"):
        EVAL.execute_pairs(
            EVAL.EvalConfig(model="m", workspace=Path("."), trials=1),
            [EVAL.Task(task_id="t", prompt="p")],
            transport,
        )
    assert len(calls) == 1


def test_ledger_retry_and_unknown_reconciliation() -> None:
    ledger = EVAL.BudgetLedger(100)
    first = ledger.reserve(100)
    ledger.reconcile(first, 80)  # observed usage: 80 spent, 20 back
    assert ledger.spent == 80 and ledger.remaining() == 20
    second = ledger.reserve(20)  # a retry fits exactly in what is left
    ledger.reconcile(second, None)  # missing final usage stays unresolved
    assert ledger.unresolved == 20
    assert ledger.remaining() == 0
    with pytest.raises(EVAL.BudgetExceeded):
        ledger.reserve(1)


def test_duplicate_success_records_count_one_logical_success() -> None:
    event = EVAL.UsageEvent(provider="p", request_id="r", attempt_id="a", input_tokens=100)
    summary = EVAL.summarize(
        [
            EVAL.Attempt("t", 0, "adaptive", 0, "", True, event),
            EVAL.Attempt("t", 0, "adaptive", 1, "", True, event),
        ]
    )
    assert summary["attempts"] == 2
    assert summary["logical_tasks"] == 1
    assert summary["accepted"] == 1
    assert summary["total_tokens"] == 100  # billed once


def test_main_refuses_strict_live_when_unbounded(
    monkeypatch: Any, capsys: Any, tmp_path: Path
) -> None:
    tasks = tmp_path / "tasks.json"
    tasks.write_text("[]")
    monkeypatch.setenv("TERSE_LIVE_EVAL", "1")
    monkeypatch.setenv("TERSE_EVAL_MODEL", "m")
    monkeypatch.setenv("TERSE_EVAL_MAX_TOKENS", "10")
    monkeypatch.setenv("TERSE_EVAL_MAX_WALL_SECONDS", "5")
    assert EVAL.main(["--tasks", str(tasks)]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["live"] is False
    assert "soft threshold" in payload["refused"]


def test_main_rejects_cli_and_environment_model_conflict(monkeypatch: Any, capsys: Any) -> None:
    monkeypatch.setenv("TERSE_LIVE_EVAL", "1")
    monkeypatch.setenv("TERSE_EVAL_MODEL", "env-model")
    monkeypatch.setenv("TERSE_EVAL_MAX_TOKENS", "10")
    monkeypatch.setenv("TERSE_EVAL_MAX_WALL_SECONDS", "5")
    assert EVAL.main(["--model", "cli-model", "--tasks", "unused.json"]) == 2
    assert "conflicting models" in capsys.readouterr().err
