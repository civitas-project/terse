"""R1 F02: omission markers are bound evidence, never a bare count."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent

SOURCE = "def helper_1():\n    return 1\ndef helper_2():\n    return 2\n"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location(
        "worker_paired_r1_source", REPO / "benchmarks" / "worker_paired.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


WORKER = _load()


def evidence(visible: str, source: str = SOURCE) -> bool:
    return WORKER._source_evidence(source, visible)


def test_exact_source_is_the_only_trivially_accepted_form() -> None:
    assert evidence(SOURCE)


def test_arbitrary_marker_like_text_is_rejected() -> None:
    assert not evidence("FAKE 4 lines omitted arbitrary text")


def test_bare_count_without_a_bound_range_is_rejected() -> None:
    assert not evidence("[... 4 lines omitted]")


def test_whole_source_omission_is_rejected() -> None:
    assert not evidence("... [L1-L4: 4 lines omitted]")


def test_marker_must_start_at_the_next_expected_line() -> None:
    assert not evidence("def helper_1():\n... [L3-L3: 1 lines omitted]\n    return 2")


def test_marker_range_must_not_overflow_the_source() -> None:
    assert not evidence("def helper_1():\n... [L2-L9: 8 lines omitted]\n    return 2")


def test_zero_and_negative_counts_are_rejected() -> None:
    assert not evidence("def helper_1():\n... [L2-L2: 0 lines omitted]\n    return 2")
    assert not evidence("def helper_1():\n... [L2-L2: -1 lines omitted]\n    return 2")


def test_count_must_equal_the_bound_span() -> None:
    assert not evidence("def helper_1():\n... [L2-L2: 2 lines omitted]\n    return 2")


def test_overlapping_or_reordered_ranges_are_rejected() -> None:
    visible = "def helper_1():\n... [L2-L2: 1 lines omitted]\n... [L2-L2: 1 lines omitted]\n"
    assert not evidence(visible)


def test_comment_like_marker_is_not_a_documented_marker() -> None:
    assert not evidence("def helper_1():\n# ... [L2-L2: 1 lines omitted]\n    return 2")


def test_marker_indentation_must_fit_the_omitted_span() -> None:
    assert not evidence(
        "def helper_1():\n  ... [L2-L2: 1 lines omitted]\ndef helper_2():\n    return 2"
    )


def test_bound_body_omission_with_visible_anchors_is_accepted() -> None:
    visible = "def helper_1():\n    ... [L2-L2: 1 lines omitted]\ndef helper_2():\n    return 2"
    assert evidence(visible)


def test_documented_header_is_accepted_only_first() -> None:
    header = "terse-filtered: tool=shell format=source status=success\n"
    assert evidence(header + SOURCE)
    assert not evidence(SOURCE + header)


def test_swapped_bodies_are_rejected() -> None:
    visible = "def helper_1():\n    return 2\ndef helper_2():\n    return 1"
    assert not evidence(visible)


def test_comment_span_must_contain_only_comment_or_blank_lines() -> None:
    source = "def f():\n    x = 1\n    # note\n    y = 2\n"
    assert not evidence("def f():\n... [L2-L3: 2 comment/blank lines omitted]\n    y = 2", source)
    assert evidence(
        "def f():\n    x = 1\n... [L3-L3: 1 comment/blank lines omitted]\n    y = 2", source
    )
