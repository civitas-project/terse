"""Residual directive B02/B03 regression tests.

Independent expectations: SUFFICIENT only when uniquely resolved anchors,
complete discovery, complete expansion, and all mandatory materialization
are established; budgets must bound the actual rendered surfaces.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from terse.application import TerseService
from terse.core.context import (
    BudgetedItem,
    Sufficiency,
    admit_items,
    estimate_tokens,
    render_text,
)
from terse.core.optimization import expand_dependencies

PAD = "# pad line\n" * 60


def make_ws(tmp_path: Path, files: dict[str, str]) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    for rel, content in files.items():
        path = ws / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return ws


def test_b02_clean_unique_anchor_is_sufficient(tmp_path: Path) -> None:
    ws = make_ws(tmp_path, {"m.py": "def exists_fn():\n    return 1\n" + PAD})
    svc = TerseService(ws)
    bundle = svc.build_context(anchors=("exists_fn",))
    assert bundle.sufficiency is Sufficiency.SUFFICIENT
    assert bundle.items


def test_b02_ambiguous_short_name_anchor_not_sufficient(tmp_path: Path) -> None:
    ws = make_ws(
        tmp_path,
        {
            "a.py": "def dup():\n    return 1\n" + PAD,
            "b.py": "def dup():\n    return 2\n" + PAD,
        },
    )
    svc = TerseService(ws)
    bundle = svc.build_context(anchors=("dup",))
    assert bundle.sufficiency is not Sufficiency.SUFFICIENT
    assert any(u.startswith("ambiguous-anchor:") for u in bundle.unknown)


def test_b02_unresolved_dependency_not_sufficient(tmp_path: Path) -> None:
    ws = make_ws(tmp_path, {"m.py": "def caller():\n    missing_fn()\n" + PAD})
    svc = TerseService(ws)
    bundle = svc.build_context(anchors=("caller",))
    assert bundle.sufficiency is not Sufficiency.SUFFICIENT
    assert any("missing_fn" in u for u in bundle.unknown)


def test_b02_incomplete_discovery_not_sufficient(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("chmod ineffective as root")
    ws = make_ws(
        tmp_path,
        {"keep.py": "def kfn():\n    return 1\n" + PAD, "vault/v.py": "def vfn():\n    return 2\n"},
    )
    svc = TerseService(ws)
    svc.index()
    os.chmod(ws / "vault", 0)
    try:
        bundle = svc.build_context(anchors=("kfn",))
    finally:
        os.chmod(ws / "vault", 0o755)
    assert bundle.sufficiency is not Sufficiency.SUFFICIENT
    assert any("incomplete" in u for u in bundle.unknown)


def test_b02_hop_limit_truncation_visible_and_not_sufficient(tmp_path: Path) -> None:
    graph = {"n0": ("n1",), "n1": ("n2",), "n2": ("n3",), "n3": ()}
    result = expand_dependencies(graph, seeds=("n0",), max_hops=1, max_candidates=64)
    assert result.truncated is True
    ws = make_ws(
        tmp_path,
        {
            "chain.py": (
                "def n0():\n    n1()\ndef n1():\n    n2()\n"
                "def n2():\n    n3()\ndef n3():\n    return 1\n" + PAD
            )
        },
    )
    svc = TerseService(ws)
    bundle = svc.build_context(anchors=("n0",), expand_hops=1, max_candidates=64)
    assert bundle.sufficiency is not Sufficiency.SUFFICIENT
    assert any("truncated" in u for u in bundle.unknown)


def test_b02_missing_mandatory_materialization_not_sufficient(tmp_path: Path) -> None:
    ws = make_ws(
        tmp_path,
        {
            "big.py": "x = 'needle'\n" + "# pad\n" * 300,
            "m.py": "def exists_fn():\n    return 1\n" + PAD,
        },
    )
    svc = TerseService(ws)
    svc.index()
    ref = svc.source_ref("big.py")
    assert ref is not None
    bundle = svc.build_context(anchors=(ref.ref_id, "exists_fn"))
    assert bundle.sufficiency is not Sufficiency.SUFFICIENT
    assert any("no-match:big.py" in u for u in bundle.unknown)


def test_b02_query_only_never_sufficient(tmp_path: Path) -> None:
    ws = make_ws(tmp_path, {"m.py": "def f():\n    return 'needle_x'\n" + PAD})
    svc = TerseService(ws)
    bundle = svc.build_context(query="needle_x")
    assert bundle.items
    assert bundle.sufficiency is Sufficiency.PARTIAL


def test_b02_expand_dependencies_defaults_and_bounds() -> None:
    import inspect

    sig = inspect.signature(expand_dependencies)
    assert sig.parameters["max_hops"].default == 2
    assert sig.parameters["max_candidates"].default == 64
    # Duplicate seed at capacity: visited once, and not truncation.
    result = expand_dependencies({"a": ()}, seeds=("a", "a"), max_hops=2, max_candidates=1)
    assert result.visited == ("a",)
    assert result.truncated is False
    # Duplicate seed with spare capacity: still visited exactly once.
    result = expand_dependencies(
        {"a": (), "b": ()}, seeds=("a", "a", "b"), max_hops=2, max_candidates=64
    )
    assert result.visited == ("a", "b")
    # Seed overflow at exactly max_candidates truncates.
    result = expand_dependencies({"a": (), "b": ()}, seeds=("a", "b"), max_hops=2, max_candidates=1)
    assert result.visited == ("a",)
    assert result.truncated is True
    # Cycle exhausted exactly at the hop limit is not truncation.
    result = expand_dependencies(
        {"a": ("b",), "b": ("a",)}, seeds=("a",), max_hops=1, max_candidates=64
    )
    assert result.visited == ("a", "b")
    assert result.truncated is False
    # Hop counter increments: depth is really bounded.
    chain = {f"n{i}": (f"n{i + 1}",) for i in range(8)}
    chain["n8"] = ()
    result = expand_dependencies(chain, seeds=("n0",), max_hops=3, max_candidates=64)
    assert result.visited == ("n0", "n1", "n2", "n3")
    assert result.truncated is True
    # Default hops = 2.
    result = expand_dependencies(chain, seeds=("n0",))
    assert result.visited == ("n0", "n1", "n2")
    # Default max_candidates = 64 (behavioral, not signature-only).
    wide = {f"k{i}": () for i in range(70)}
    result = expand_dependencies(wide, seeds=tuple(wide))
    assert len(result.visited) == 64
    assert result.truncated is True


def test_b03_core_admission_reserves_overhead() -> None:
    items = [BudgetedItem("mand", 10, mandatory=True), BudgetedItem("opt", 10)]
    admitted, omitted = admit_items(items, budget_tokens=25, overhead=10)
    # 25 - 10 overhead fits exactly one mandatory item of the pair of 10s.
    assert [i.item_id for i in admitted] == ["mand"]
    assert [o.item_id for o in omitted] == ["opt"]
    with pytest.raises(ValueError, match=r"^overhead must be >= 0$"):
        admit_items(items, budget_tokens=25, overhead=-1)


def test_b03_optional_items_dropped_until_budget_holds(tmp_path: Path) -> None:
    files = {f"f{i}.py": f"def probe_{i}():\n    return 'sharedtok{i}'\n" + PAD for i in range(8)}
    ws = make_ws(tmp_path, files)
    svc = TerseService(ws)
    full = svc.build_context(query="sharedtok")
    assert len(full.items) >= 4
    budget = full.used_estimate_tokens - 5
    bundle = svc.build_context(query="sharedtok", budget_tokens=budget)
    assert bundle.used_estimate_tokens <= budget
    assert any(o.reason == "budget" for o in bundle.omitted)
    assert len(bundle.items) < len(full.items)


def test_b03_tiny_budget_is_explicitly_unsatisfiable(tmp_path: Path) -> None:
    ws = make_ws(tmp_path, {"m.py": "def exists_fn():\n    return 1\n" + PAD})
    svc = TerseService(ws)
    for budget in (0, 5, 20):
        bundle = svc.build_context(anchors=("exists_fn",), budget_tokens=budget)
        assert bundle.items == ()
        assert bundle.sufficiency is Sufficiency.BLOCKED
        assert any("budget-unsatisfiable" in u for u in bundle.unknown), budget
        assert bundle.omitted, budget


def test_b03_mandatory_that_cannot_fit_is_unsatisfiable_not_partial_silent(
    tmp_path: Path,
) -> None:
    ws = make_ws(
        tmp_path, {"big.py": "def target_fn():\n    return 'unique_needle_x'\n" + "# pad\n" * 50}
    )
    svc = TerseService(ws)
    bundle = svc.build_context(anchors=("target_fn",), budget_tokens=110)
    assert bundle.sufficiency is Sufficiency.BLOCKED
    assert bundle.items == ()
    assert any("budget-unsatisfiable" in u for u in bundle.unknown)
    assert any(o.reason == "budget-unsatisfiable" for o in bundle.omitted)


def test_b03_utf8_and_json_escaping_accounted(tmp_path: Path) -> None:
    ws = make_ws(
        tmp_path, {"uni.py": "def café_fn():\n    return 'café_needle'\n" + "# café pad\n" * 60}
    )
    svc = TerseService(ws)
    full = svc.build_context(anchors=("café_fn",))
    budget = full.used_estimate_tokens - 1
    bundle = svc.build_context(anchors=("café_fn",), budget_tokens=budget)
    rendered = max(
        estimate_tokens(render_text(bundle)),
        estimate_tokens(json.dumps(bundle.to_dict(), sort_keys=True)),
    )
    assert bundle.used_estimate_tokens == rendered
    assert bundle.used_estimate_tokens <= budget or any(
        "budget-unsatisfiable" in u for u in bundle.unknown
    )
    assert bundle.sufficiency is not Sufficiency.SUFFICIENT
