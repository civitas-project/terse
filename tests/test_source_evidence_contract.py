"""M33-M40 visible-source correctness: ordered binding, not membership."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent


def _load() -> Any:
    spec = importlib.util.spec_from_file_location(
        "worker_paired", REPO / "benchmarks" / "worker_paired.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


WORKER = _load()

SOURCE = "def helper_1():\n    return 1\ndef helper_2():\n    return 2\n"


def evidence(source: str = SOURCE, visible: str | None = None) -> bool:
    return WORKER._source_evidence(source, source if visible is None else visible)


def test_unchanged_source_is_accepted() -> None:
    assert evidence()


def test_swapped_return_bodies_are_rejected() -> None:
    swapped = SOURCE.replace("return 1", "return X").replace("return 2", "return 1")
    swapped = swapped.replace("return X", "return 2")
    assert swapped != SOURCE
    assert not evidence(visible=swapped)


def test_equal_token_swap_is_rejected_by_comment_ownership() -> None:
    source = (
        "def helper_1():\n    # one\n    return value\n"
        "def helper_2():\n    # two\n    return value\n"
    )
    swapped = source.replace("# one", "# X").replace("# two", "# one").replace("# X", "# two")
    assert not evidence(source, swapped)


def test_repeated_return_in_different_scopes_is_rejected() -> None:
    source = (
        "def helper_1():\n    value = 1\n    return value\n"
        "def helper_2():\n    value = 2\n    return value\n"
    )
    swapped = source.replace("value = 1", "value = X").replace("value = 2", "value = 1")
    swapped = swapped.replace("value = X", "value = 2")
    assert not evidence(source, swapped)


def test_reordered_blocks_are_rejected() -> None:
    reordered = "def helper_2():\n    return 2\ndef helper_1():\n    return 1\n"
    assert not evidence(visible=reordered)


def test_altered_indentation_is_rejected() -> None:
    assert not evidence(visible=SOURCE.replace("    return 1", "  return 1"))


def test_missing_evidence_is_rejected() -> None:
    assert not evidence(visible="")
    assert not evidence(visible="def helper_1():\ndef helper_2():")


def test_correct_original_with_wrong_visible_body_is_rejected() -> None:
    visible = "def helper_1():\n    return 1\ndef helper_2():\n    return 99\n"
    assert not evidence(visible=visible)


def test_valid_reductions_with_contract_markers_are_accepted() -> None:
    header = "terse-filtered: tool=shell format=source status=success\n"
    assert evidence(visible=header + SOURCE)
    # R1: the marker must bind an explicit source range and count; a bare
    # count is not proof of semantic preservation.
    omitted = SOURCE.replace(
        "def helper_1():\n    return 1\n", "def helper_1():\n    ... [L2-L2: 1 line omitted]\n"
    )
    assert evidence(visible=omitted)
    assert not evidence(
        visible=SOURCE.replace(
            "def helper_1():\n    return 1\n", "def helper_1():\n    [...] 1 line omitted\n"
        )
    )


def test_numeric_json_control_stays_typed() -> None:
    original = b'{"n": 1.20E+003, "m": -0}'
    assert WORKER._meaning_ok("precision_json", original, '{"n":1.20E+003,"m":-0}', [])
    assert not WORKER._meaning_ok("precision_json", original, '{"n":1200,"m":0}', [])
