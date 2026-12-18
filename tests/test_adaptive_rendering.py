"""Adaptive context rendering (M05): typed decisions, exact fallbacks."""

from __future__ import annotations

import csv
import io
import json
import re

import pytest

from terse.core.rendering import (
    RenderDecision,
    choose_rendering,
    parse_json_strict,
    render_json_text,
    render_log,
    render_structured,
    render_table,
    render_unknown,
    render_verbatim,
)

LEGACY_ROWS = "\n".join(
    f"omitted: ref=src_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa relpath=pkg/module_{i}.py reason=budget"
    for i in range(6)
)


def _table(columns, rows, legacy=LEGACY_ROWS):
    return render_table(columns, rows, legacy_text=legacy)


# -- Tables: deterministic CSV, header once, exact round-trip -----------------


def test_table_wins_on_homogeneous_rows_and_roundtrips() -> None:
    rows = [
        ("a.py", 1, True),
        ("b.py", 22, False),
        ("c.py", 333, True),
    ]
    decision = _table(["path", "line", "ok"], rows)
    assert decision.mode == "adaptive"
    assert decision.kind == "table"
    lines = decision.text.splitlines()
    assert lines[0] == "path:string,line:integer,ok:boolean"
    parsed = list(csv.reader(io.StringIO(decision.text)))
    assert parsed[0][0] == "path:string"
    assert [row[0] for row in parsed[1:]] == ["a.py", "b.py", "c.py"]
    assert [row[1] for row in parsed[1:]] == ["1", "22", "333"]


def test_table_csv_dialect_edge_cases_roundtrip() -> None:
    rows = [
        ("has,comma", 'quote"inside', "multi\nline"),
        ("plain", "tab\there", "007"),
        (None, "null", "kept"),
    ]
    columns = ["path", "note", "id"]
    decision = render_table(columns, rows, legacy_text="x" * 4000)
    assert decision.mode == "adaptive", decision.reason
    parsed = list(csv.reader(io.StringIO(decision.text)))
    data = parsed[1:]
    assert data[0][0] == "has,comma"
    assert data[0][1] == 'quote"inside'
    assert data[0][2] == "multi\nline"
    assert data[1][2] == "007"
    assert data[2][0] == ""


def test_table_rejects_unroundtrippable_columns() -> None:
    # Empty string is indistinguishable from a missing value.
    assert _table(["a"], [("",)]).mode == "legacy"
    # Heterogeneous types in one column.
    assert _table(["a"], [("x",), (1,)]).mode == "legacy"
    # Ragged rows.
    assert _table(["a", "b"], [("x",)]).mode == "legacy"
    # Non-scalar cells.
    assert _table(["a"], [({"k": 1},)]).mode == "legacy"
    # Duplicate or empty column names.
    assert _table(["a", "a"], [("x", "y")]).mode == "legacy"
    assert _table([""], [("x",)]).mode == "legacy"


def test_table_prefers_legacy_without_gain() -> None:
    decision = _table(["a"], [("x",)], legacy="a\nx")
    assert decision.mode == "legacy"
    assert decision.reason == "no_gain"


def test_table_bounds() -> None:
    rows = [("x",)] * 5
    assert render_table(["a"], rows, legacy_text="y" * 5000, max_rows=4).mode == "legacy"


def test_table_accounts_for_renderer_overhead() -> None:
    rows = [("x",)]
    legacy = "y" * 20
    assert render_table(["a"], rows, legacy_text=legacy).mode == "adaptive"
    overhead = "omitted rows (ref,relpath,reason):\n"
    assert render_table(["a"], rows, legacy_text=legacy, overhead_text=overhead).mode == "legacy"


# -- Verbatim spans: never normalized ----------------------------------------


def test_verbatim_preserves_exact_span() -> None:
    span = "  def f():\r\n\treturn 'é'  \r\n- removed\r\n+ added  \r\n"
    decision = render_verbatim(
        span, legacy_text="folded summary", provenance="[source: a.py L1-5]", required=True
    )
    assert decision.mode == "adaptive"
    assert decision.text.endswith(span)
    assert decision.text.startswith("[source: a.py L1-5]\n")
    assert span in decision.text  # byte-identical, including CRLF and markers


def test_verbatim_no_gain_prefers_legacy_unless_required() -> None:
    span = "short span"
    assert render_verbatim(span, legacy_text="x").mode == "legacy"
    assert render_verbatim(span, legacy_text="x", required=True).mode == "adaptive"


# -- Structured data: compact JSON, exact values -----------------------------


def test_structured_preserves_types_nesting_order_and_values() -> None:
    value = {"z": [1, 2.5, None, True], "a": {"nested": "é"}, "n": 12345678901234567890}
    legacy = json.dumps(value, indent=4)
    decision = render_structured(value, legacy_text=legacy)
    assert decision.mode == "adaptive"
    assert json.loads(decision.text) == value
    assert list(json.loads(decision.text)) == ["z", "a", "n"]


def test_structured_falls_back_safely() -> None:
    assert render_structured(object(), legacy_text="legacy").mode == "legacy"
    assert render_structured({"a": 1}, legacy_text='{"a": 1}').mode == "legacy"


def test_parse_json_strict_rejects_ambiguous_input() -> None:
    assert parse_json_strict('{"a": 1}') == {"a": 1}
    assert parse_json_strict('{"a": 1, "a": 2}') is None  # duplicate keys
    assert parse_json_strict('{"a": NaN}') is None  # non-finite
    assert parse_json_strict("[" * 40 + "]" * 40) is None  # unbounded nesting
    assert parse_json_strict("not json") is None


def test_render_json_text_only_for_structured_payloads() -> None:
    payload = json.dumps({"rows": [{"path": "a.py", "line": i} for i in range(30)]}, indent=2)
    decision = render_json_text(payload)
    assert decision.mode == "adaptive"
    assert json.loads(decision.text) == json.loads(payload)
    assert render_json_text("plain shell output").mode == "legacy"
    assert render_json_text('{"a": 1}').mode == "legacy"  # no gain


# -- M10: exact JSON literals (no float round-trip) ---------------------------


def numeric_fixture(literal: str) -> str:
    return (
        "[\n"
        + ",\n".join(
            '    {   "n":    ' + literal + ',     "line":    ' + str(i) + "     }"
            for i in range(160)
        )
        + "\n]"
    )


@pytest.mark.parametrize(
    "literal",
    ["1e-400", "1e400", "1.234567890123456789", "-0", "-0.000", "1.20E+003", "9007199254740993"],
)
def test_render_json_text_preserves_numeric_lexemes(literal: str) -> None:
    source = numeric_fixture(literal)
    decision = render_json_text(source)
    assert decision.mode == "adaptive", decision.reason
    assert re.findall(r'"n":([^,}]+)', decision.text) == [literal] * 160

    # Independent oracle: numbers arrive as tagged literal strings.
    def tagged_int(text: str) -> str:
        return f"int:{text}"

    def tagged_float(text: str) -> str:
        return f"float:{text}"

    expected = json.loads(source, parse_int=tagged_int, parse_float=tagged_float)
    actual = json.loads(decision.text, parse_int=tagged_int, parse_float=tagged_float)
    assert actual == expected


def test_render_json_text_preserves_string_tokens() -> None:
    values = [
        "has spaces  and\ttabs",
        'quote " and backslash \\ inside',
        "C:\\temp\\path",
        "https://example.test/a?b=c&d=e",
        "12345",
        "日本語 émoji 🚀",
        "line1\nline2",
    ]
    source = (
        "[\n"
        + ",\n".join(
            '    {   "s":    ' + json.dumps(value, ensure_ascii=False) + "   }" for value in values
        )
        + "\n]"
    )
    decision = render_json_text(source)
    assert decision.mode == "adaptive", decision.reason
    assert json.loads(decision.text) == json.loads(source)
    for value in values:
        assert json.dumps(value, ensure_ascii=False) in decision.text


def test_render_json_text_keeps_key_spelling_and_order() -> None:
    source = '{\n  "Zeta": 1,\n  "\\u0061lpha": 2,\n  "beta": 3\n}'
    decision = render_json_text(source)
    assert decision.mode == "adaptive"
    assert decision.text == '{"Zeta":1,"\\u0061lpha":2,"beta":3}'


@pytest.mark.parametrize(
    "bad",
    [
        '{"a": 1, "a": 2}',
        '{"a": 1, "\\u0061": 2}',
        '{"a": NaN}',
        '{"a": Infinity}',
        '{"a": -Infinity}',
        '{"a": 01}',
        '{"a": 1.}',
        '{"a": 1e}',
        '{"a": +1}',
        '{"a": 1} trailing',
        '{"a": "\\ud800"}',
        '{"a": "\\q"}',
        "[" * 40 + "]" * 40,
        "{",
        "",
    ],
)
def test_render_json_text_falls_back_on_invalid_or_ambiguous(bad: str) -> None:
    decision = render_json_text(bad)
    assert decision.mode == "legacy"
    assert decision.text == bad


def test_render_json_text_prefers_legacy_when_already_compact() -> None:
    compact = '{"a":1,"b":[1,2,3]}'
    assert render_json_text(compact).mode == "legacy"


def test_render_json_text_keeps_whitespace_inside_strings() -> None:
    source = '{ "a": "  padded  ", "b": [ 1, 2 ] }'
    decision = render_json_text(source)
    assert decision.mode == "adaptive"
    assert decision.text == '{"a":"  padded  ","b":[1,2]}'


def test_render_json_text_bounds_before_parsing() -> None:
    huge = '{"a": "' + "x" * (300 * 1024) + '"}'
    decision = render_json_text(huge)
    assert decision.mode == "legacy"
    assert decision.text == huge


def test_transform_tool_output_unpaired_surrogate_passes_through() -> None:
    from terse.core.optimization import ExecutionEvidence, transform_tool_output

    source = '{"broken": "' + "\ud800" + '", "pad": "' + "x" * 2000 + '"}'
    evidence = ExecutionEvidence(
        tool="bash", output=source, exit_code=0, status="success", command="cat report.json"
    )
    result = transform_tool_output(evidence, recoverable=True, min_bytes=0, adaptive=True)
    assert result.action == "pass"
    assert result.output == source


# -- Logs and unknown input ---------------------------------------------------


def test_logs_and_unknown_keep_existing_text() -> None:
    assert render_log("pytest summary").text == "pytest summary"
    assert render_log("pytest summary").mode == "legacy"
    assert render_unknown("<terse-workspace-context>").mode == "legacy"


# -- Candidate selection ------------------------------------------------------


def test_choose_rendering_prefers_cheapest_and_ties_go_legacy() -> None:
    cheap = RenderDecision("adaptive", "json", "x", "r", 1)
    pricey = RenderDecision("adaptive", "json", "y" * 100, "r", 25)
    assert choose_rendering([pricey, cheap], legacy_text="legacy").text == "x"
    tie = RenderDecision("adaptive", "json", "z", "r", 2)
    assert choose_rendering([tie], legacy_text="leg").mode == "legacy"


# -- Integration: tool-output path -------------------------------------------


def test_transform_tool_output_adaptive_json_path() -> None:
    from terse.core.optimization import ExecutionEvidence, transform_tool_output

    payload = json.dumps(
        {"results": [{"path": f"src/mod_{i}.py", "line": i, "ok": True} for i in range(40)]},
        indent=2,
    )
    evidence = ExecutionEvidence(
        tool="bash",
        output=payload,
        exit_code=0,
        status="success",
        command="cat report.json",
    )
    legacy = transform_tool_output(evidence, recoverable=True, min_bytes=1024)
    adaptive = transform_tool_output(evidence, recoverable=True, min_bytes=1024, adaptive=True)
    assert legacy.action == "pass"
    assert adaptive.action == "transform"
    assert adaptive.format == "json"
    assert json.loads(adaptive.output) == json.loads(payload)


# -- Integration: real model-visible context assembly -----------------------


def test_render_text_adaptive_omitted_table() -> None:
    from terse.core.context import ContextBundle, OmittedRef, Sufficiency, render_text

    omitted = tuple(
        OmittedRef(
            ref_id=f"src_{'a' * 32}",
            relpath=f"pkg/deeply/nested/module_{i}.py",
            reason="budget_exceeded",
        )
        for i in range(6)
    )
    bundle = ContextBundle(
        workspace_id="ws",
        generation=1,
        sufficiency=Sufficiency.SUFFICIENT,
        budget_tokens=100,
        used_estimate_tokens=0,
        items=(),
        omitted=omitted,
        unknown=(),
    )
    legacy_text = render_text(bundle)
    adaptive_text = render_text(bundle, adaptive=True)
    for item in omitted:
        assert item.ref_id in adaptive_text
        assert item.relpath in adaptive_text
        assert item.reason in adaptive_text
    assert len(adaptive_text.encode()) < len(legacy_text.encode())


def test_render_text_skips_table_when_header_costs_more_than_it_saves() -> None:
    from terse.core.context import ContextBundle, OmittedRef, Sufficiency, render_text

    omitted = (
        OmittedRef(ref_id="r1", relpath="a.py", reason="budget"),
        OmittedRef(ref_id="r2", relpath="b.py", reason="budget"),
    )
    bundle = ContextBundle(
        workspace_id="ws",
        generation=1,
        sufficiency=Sufficiency.PARTIAL,
        items=(),
        omitted=omitted,
        unknown=(),
    )
    adaptive_text = render_text(bundle, adaptive=True)
    assert "omitted rows" not in adaptive_text
    for item in omitted:
        assert f"omitted: ref={item.ref_id} relpath={item.relpath}" in adaptive_text
