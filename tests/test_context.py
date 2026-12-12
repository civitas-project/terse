"""Context compiler behavior through the application use case (ARCH §5)."""

from terse.application import TerseService
from terse.core.context import Fidelity, Sufficiency, render_text

BIG = '''
def allocate(size):
    """Allocate a buffer."""
    return _allocate_impl(size)


def helper(size):
    return allocate(size + 1)


class Store:
    def fetch(self, key):
        return self._fetch(key)

    def _fetch(self, key):
        return helper(1)
'''


def make_ws(tmp_path, content: str = BIG, name: str = "big.py"):
    ws = tmp_path / "ws"
    ws.mkdir()
    # pad beyond the 1 KiB small-file bypass so fidelity behavior is observable
    (ws / name).write_text(content + "\n# padding line\n" * 80)
    return ws


def test_all_fidelity_levels(tmp_path) -> None:
    svc = TerseService(make_ws(tmp_path))
    expectations = {
        Fidelity.L0: lambda b: "big.py" in b,
        Fidelity.L1: lambda b: "def allocate" in b.split("---")[0] or "def allocate" in b,
        Fidelity.L2: lambda b: "method Store.fetch" in b or "function allocate" in b,
        Fidelity.L3: lambda b: "def allocate" in b and "Allocate a buffer" in b,
        Fidelity.L4: lambda b: "def helper" in b and "class Store" in b,
    }
    for fidelity, check in expectations.items():
        bundle = svc.build_context(anchors=("allocate",), fidelity=fidelity)
        assert bundle.items, fidelity
        assert bundle.items[0].fidelity is fidelity, fidelity
        assert check(render_text(bundle)), fidelity


def test_high_risk_forces_exact_excerpt(tmp_path) -> None:
    svc = TerseService(make_ws(tmp_path))
    bundle = svc.build_context(anchors=("allocate",), fidelity=Fidelity.L1, high_risk=True)
    assert bundle.items[0].fidelity is Fidelity.L3
    assert "def allocate(size):" in bundle.items[0].body


def test_small_file_bypass_returns_full_original(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "tiny.py").write_text("def one():\n    return 1\n\ndef two():\n    return 2\n")
    svc = TerseService(ws)
    bundle = svc.build_context(anchors=("one",), fidelity=Fidelity.L3)
    assert bundle.items
    assert bundle.items[0].fidelity is Fidelity.L4
    assert "def two" in bundle.items[0].body


def test_budget_partial_is_explicit_never_silent_truncation(tmp_path) -> None:
    svc = TerseService(make_ws(tmp_path))
    bundle = svc.build_context(anchors=("allocate", "helper", "Store"), budget_tokens=60)
    # B03: at 60 tokens no mandatory item fits with mandatory metadata, so
    # the result is an explicit budget-unsatisfiable BLOCKED response (a
    # status downgrade alone would not be budget enforcement).
    assert bundle.sufficiency is Sufficiency.BLOCKED
    assert bundle.items == ()
    assert any("budget-unsatisfiable" in u for u in bundle.unknown)
    assert bundle.omitted
    # admitted items are complete excerpts, never cut mid-item
    live = (svc.root / "big.py").read_bytes()
    for item in bundle.items:
        if item.span is not None:
            assert item.body.encode() == live[item.span.start : item.span.end]


def test_dependency_expansion_cycles_terminate(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    content = """
def ping(n):
    return pong(n - 1)


def pong(n):
    return ping(n - 1) if n > 0 else missing_leaf(n)
"""
    (ws / "cyc.py").write_text(content + "\n# pad\n" * 60)
    svc = TerseService(ws)
    bundle = svc.build_context(anchors=("ping",), expand_hops=4, query="ping")
    names = [render_text(bundle)]
    assert "def ping" in names[0]
    assert "def pong" in names[0]
    assert any("missing_leaf" in u for u in bundle.unknown)


def test_missing_anchor_reported_unknown(tmp_path) -> None:
    svc = TerseService(make_ws(tmp_path))
    bundle = svc.build_context(anchors=("no_such_symbol",))
    assert bundle.items == ()
    assert any("no_such_symbol" in u for u in bundle.unknown)


def test_rendering_stable_across_repeated_builds(tmp_path) -> None:
    svc = TerseService(make_ws(tmp_path))
    first = render_text(svc.build_context(query="allocate"))
    second = render_text(svc.build_context(query="allocate"))
    assert first == second


def test_lexical_query_finds_symbols_and_files(tmp_path) -> None:
    svc = TerseService(make_ws(tmp_path))
    bundle = svc.build_context(query="fetches")  # no match -> unknown, no crash
    assert bundle.sufficiency is Sufficiency.UNKNOWN or bundle.items == ()
    bundle = svc.build_context(query="fetch")
    assert bundle.items
    assert any("fetch" in i.body or "fetch" in i.relpath for i in bundle.items)


def test_overlapping_anchor_spans_merged_not_duplicated(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    content = """
class Outer:
    def method(self):
        def inner():
            return 1
        return inner()
"""
    (ws / "nest.py").write_text(content + "\n# pad\n" * 220)
    svc = TerseService(ws)
    bundle = svc.build_context(anchors=("Outer.method", "Outer.method.inner"))
    spans = [i.span for i in bundle.items if i.span is not None]
    for a in spans:
        for b in spans:
            if a is b:
                continue
            assert a.end <= b.start or b.end <= a.start, "overlapping duplicate spans served"
