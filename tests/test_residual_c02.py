"""C02: mandatory evidence admission.

Independent expectations: a dependency reached directly from an explicit
anchor is required evidence; if a budget drops it, the bundle cannot be
SUFFICIENT and the omission must be reported as `budget-unsatisfiable`.
Dependencies beyond the direct horizon stay relevant-but-optional, and
mandatory status survives candidate deduplication and span merging.
"""

from __future__ import annotations

import json
from pathlib import Path

from terse.application import TerseService
from terse.core.context import Sufficiency, estimate_tokens, render_text

PAD = "# pad line\n" * 60


def make_ws(tmp_path: Path, files: dict[str, str]) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    for rel, content in files.items():
        path = ws / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return ws


def assert_rendered_used(bundle) -> None:
    rendered = max(
        estimate_tokens(render_text(bundle)),
        estimate_tokens(json.dumps(bundle.to_dict(), sort_keys=True)),
    )
    assert bundle.used_estimate_tokens == rendered


def test_c02_direct_anchor_dependency_is_mandatory_under_budget(tmp_path: Path) -> None:
    dep_body = "".join(f"    step_{i} = {i}\n" for i in range(60))
    ws = make_ws(
        tmp_path,
        {
            "main.py": (
                "from dep import dep_fn\n\n\ndef anchor_fn():\n    return dep_fn()\n" + PAD
            ),
            "dep.py": f"def dep_fn():\n{dep_body}    return step_0\n" + PAD,
        },
    )
    svc = TerseService(ws)
    svc.index()
    dep_ref = svc.source_ref("dep.py")
    assert dep_ref is not None
    full = svc.build_context(anchors=("anchor_fn",), expand_hops=1)
    assert any(i.ref_id == dep_ref.ref_id for i in full.items), "dependency not materialized"
    budget = full.used_estimate_tokens - 1
    bundle = svc.build_context(anchors=("anchor_fn",), expand_hops=1, budget_tokens=budget)
    # The budget cannot hold the anchor and its required dependency together.
    assert bundle.sufficiency is not Sufficiency.SUFFICIENT
    assert any(
        o.ref_id == dep_ref.ref_id and o.reason == "budget-unsatisfiable" for o in bundle.omitted
    ), bundle.omitted
    assert_rendered_used(bundle)
    assert bundle.used_estimate_tokens <= budget


def test_c02_mandatory_survives_candidate_deduplication(tmp_path: Path) -> None:
    dep_body = "".join(f"    step_{i} = {i}\n" for i in range(60))
    ws = make_ws(
        tmp_path,
        {
            "main.py": (
                "from dep import dep_fn\n\n\ndef anchor_fn():\n    return dep_fn()\n" + PAD
            ),
            "dep.py": f"def dep_fn():\n{dep_body}    return step_0\n" + PAD,
        },
    )
    svc = TerseService(ws)
    svc.index()
    dep_ref = svc.source_ref("dep.py")
    assert dep_ref is not None
    # The query adds dep_fn as an optional symbol candidate before expansion
    # reaches it as a required dependency; the dedup must upgrade, not drop.
    full = svc.build_context(query="dep_fn", anchors=("anchor_fn",), expand_hops=1)
    assert any(i.ref_id == dep_ref.ref_id for i in full.items)
    budget = full.used_estimate_tokens - 1
    bundle = svc.build_context(
        query="dep_fn", anchors=("anchor_fn",), expand_hops=1, budget_tokens=budget
    )
    assert bundle.sufficiency is not Sufficiency.SUFFICIENT
    assert any(
        o.ref_id == dep_ref.ref_id and o.reason == "budget-unsatisfiable" for o in bundle.omitted
    ), bundle.omitted


def test_c02_two_hop_dependency_stays_optional(tmp_path: Path) -> None:
    c_body = "".join(f"    step_{i} = {i}\n" for i in range(60))
    ws = make_ws(
        tmp_path,
        {
            "chain.py": (
                "def a_fn():\n    return b_fn()\n\n\n"
                "def b_fn():\n    return c_fn()\n\n\n"
                f"def c_fn():\n{c_body}    return step_0\n" + PAD
            )
        },
    )
    svc = TerseService(ws)
    full = svc.build_context(anchors=("a_fn",), expand_hops=2)
    c_ref = svc.source_ref("chain.py")
    assert c_ref is not None
    assert any(i.ref_id == c_ref.ref_id and "step_59" in i.body for i in full.items)
    budget = full.used_estimate_tokens - 1
    bundle = svc.build_context(anchors=("a_fn",), expand_hops=2, budget_tokens=budget)
    # The far dependency is relevant, not required: dropping it is an
    # ordinary budget omission and does not by itself invalidate the scope.
    assert bundle.sufficiency is Sufficiency.SUFFICIENT
    assert any(o.reason == "budget" for o in bundle.omitted)
    assert not any(o.reason == "budget-unsatisfiable" for o in bundle.omitted)


def test_c02_mandatory_survives_span_merging(tmp_path: Path) -> None:
    inner_body = "".join(f"        step_{i} = {i}\n" for i in range(60))
    ws = make_ws(
        tmp_path,
        {
            "nested.py": (
                "def outer():\n    def inner():\n"
                f"{inner_body}"
                "        return step_0\n    return inner()\n" + PAD
            )
        },
    )
    svc = TerseService(ws)
    full = svc.build_context(anchors=("outer",), query="inner")
    assert full.items
    budget = full.used_estimate_tokens - 1
    bundle = svc.build_context(anchors=("outer",), query="inner", budget_tokens=budget)
    # The merged excerpt contains mandatory anchor evidence; it cannot be
    # dropped as if it were optional.
    assert bundle.sufficiency is not Sufficiency.SUFFICIENT
    assert any(o.reason == "budget-unsatisfiable" for o in bundle.omitted)


def test_c02_budget_unsatisfiable_survives_unknown_truncation() -> None:
    unknown = [f"aaa:{i}" for i in range(149)]
    unknown.append("budget-unsatisfiable:minimum-valid-response-exceeds-budget")
    capped = TerseService._cap_unknown(unknown)
    assert len(capped) <= 100
    assert any(u.startswith("budget-unsatisfiable") for u in capped)
    assert capped[-1].startswith("unknown-truncated:")
