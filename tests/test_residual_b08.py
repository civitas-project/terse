"""B08 dependency-expansion seeding tests.

Approved retrieval policy (ARCH §5): exact anchors/symbols and lexical
search first, then structural evidence and bounded dependency expansion.
Query-matched symbols must therefore seed expansion just like explicit
anchors, under the same evidence-based graph and bounds.
"""

from __future__ import annotations

from pathlib import Path

from terse.application import TerseService
from terse.core.context import Sufficiency

PAD = "# pad line\n" * 200


def make_ws(tmp_path: Path, files: dict[str, str]) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    for rel, content in files.items():
        path = ws / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return ws


def test_b08_query_matched_symbol_seeds_expansion_same_file(tmp_path: Path) -> None:
    ws = make_ws(
        tmp_path,
        {
            "m.py": "def outer_marker():\n    return inner_payload()\n\n\n"
            "def inner_payload():\n    return 'inner_body'\n" + PAD
        },
    )
    svc = TerseService(ws)
    bundle = svc.build_context(query="outer_marker")
    bodies = " ".join(item.body for item in bundle.items)
    assert "inner_body" in bodies  # dependency reached without an anchor
    # Query-only retrieval never establishes semantic coverage (B02).
    assert bundle.sufficiency is Sufficiency.PARTIAL


def test_b08_query_seeded_expansion_import_supported_cross_file(tmp_path: Path) -> None:
    ws = make_ws(
        tmp_path,
        {
            "a.py": "import b\n\ndef caller_fn():\n    return b.only_in_b()\n" + PAD,
            "b.py": "def only_in_b():\n    return 'cross_body'\n" + PAD,
        },
    )
    svc = TerseService(ws)
    bundle = svc.build_context(query="caller_fn")
    assert any("cross_body" in item.body for item in bundle.items)


def test_b08_query_seeded_expansion_hop_limit_truncates_visibly(tmp_path: Path) -> None:
    ws = make_ws(
        tmp_path,
        {
            "chain.py": (
                "def q0():\n    q1()\ndef q1():\n    q2()\n"
                "def q2():\n    q3()\ndef q3():\n    return 'deep'\n" + PAD
            )
        },
    )
    svc = TerseService(ws)
    bundle = svc.build_context(query="q0", expand_hops=1)
    assert bundle.sufficiency is Sufficiency.PARTIAL
    assert any("truncated" in u for u in bundle.unknown)
    assert all("deep" not in item.body for item in bundle.items)


def test_b08_query_seeded_expansion_respects_ambiguity(tmp_path: Path) -> None:
    ws = make_ws(
        tmp_path,
        {
            "a.py": "def dup():\n    return 'a_dup'\ndef caller():\n    dup()\n" + PAD,
            "b.py": "def dup():\n    return 'b_dup_secret'\n" + PAD,
        },
    )
    svc = TerseService(ws)
    bundle = svc.build_context(query="caller")
    assert any("unresolved-call:dup" in u for u in bundle.unknown)
    assert all("b_dup_secret" not in item.body for item in bundle.items)


def test_b08_anchor_expansion_unchanged(tmp_path: Path) -> None:
    ws = make_ws(
        tmp_path,
        {"m.py": "def outer():\n    return inner()\ndef inner():\n    return 7\n" + PAD},
    )
    svc = TerseService(ws)
    bundle = svc.build_context(anchors=("outer",))
    assert any("return 7" in item.body for item in bundle.items)
    assert bundle.sufficiency is Sufficiency.SUFFICIENT
