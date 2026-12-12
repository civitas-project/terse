"""Context engine core: fidelity, budget, merging, rendering (ARCH §5)."""

from hypothesis import given, settings
from hypothesis import strategies as st

from terse.core.context import (
    BudgetedItem,
    Candidate,
    ContextBundle,
    ContextRequest,
    Fidelity,
    Sufficiency,
    admit_items,
    estimate_tokens,
    merge_spans,
    rank_candidates,
    render_text,
    resolve_fidelity,
    sufficiency_for,
)
from terse.core.information import SourceSpan


def span(start: int, end: int, ref: str = "src_a") -> SourceSpan:
    return SourceSpan(
        ref_id=ref, version_digest="d" * 64, start=start, end=end, line_start=1, line_end=1
    )


def test_merge_overlapping_and_adjacent_spans() -> None:
    merged = merge_spans([span(10, 20), span(0, 5), span(5, 12), span(30, 40)])
    assert [(s.start, s.end) for s in merged] == [(0, 20), (30, 40)]


def test_merge_unsorted_input_is_deterministic() -> None:
    a = merge_spans([span(30, 40), span(0, 5)])
    b = merge_spans([span(0, 5), span(30, 40)])
    assert a == b


@given(st.lists(st.tuples(st.integers(0, 50), st.integers(0, 50)), max_size=20))
@settings(max_examples=60, deadline=None)
def test_merge_spans_preserve_union_coverage(pairs):
    spans = [span(min(a, b), max(a, b)) for a, b in pairs]
    merged = merge_spans(spans)

    def covered(items):
        out = set()
        for s in items:
            out.update(range(s.start, s.end))
        return out

    assert covered(merged) == covered(spans)
    for left, right in zip(merged, merged[1:], strict=False):
        assert left.end < right.start  # disjoint and non-adjacent after merging


@given(
    st.lists(
        st.builds(
            lambda a, b: (a, b),
            st.integers(0, 30),
            st.integers(0, 30),
        ),
        max_size=12,
    )
)
@settings(max_examples=40, deadline=None)
def test_span_byte_reconstruction_from_original(pairs):
    original = bytes(range(64))
    spans = [span(min(a, b), max(a, b)) for a, b in pairs]
    merged = merge_spans(spans)
    rebuilt = b"".join(original[s.start : s.end] for s in merged)
    covered = set()
    for s in spans:
        covered.update(range(s.start, s.end))
    assert rebuilt == bytes(original[i] for i in sorted(covered))


def test_resolve_fidelity_auto_and_high_risk() -> None:
    assert resolve_fidelity(Fidelity.AUTO, high_risk=False) is Fidelity.L3
    assert resolve_fidelity(Fidelity.AUTO, high_risk=True) is Fidelity.L3
    assert resolve_fidelity(Fidelity.L1, high_risk=True) is Fidelity.L3
    assert resolve_fidelity(Fidelity.L2, high_risk=False) is Fidelity.L2
    assert resolve_fidelity(Fidelity.L0, high_risk=False) is Fidelity.L0


def test_estimate_tokens_is_labelled_estimate_not_measurement() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("a") == 1
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcde") == 2


def test_admit_items_budget_is_atomic_and_partial_never_silent() -> None:
    items = [
        BudgetedItem(item_id="a", cost=10, mandatory=True),
        BudgetedItem(item_id="b", cost=10, mandatory=True),
        BudgetedItem(item_id="c", cost=5, mandatory=False),
    ]
    admitted, omitted = admit_items(items, budget_tokens=15)
    assert [i.item_id for i in admitted] == ["a", "c"]
    assert [(o.item_id, o.reason) for o in omitted] == [("b", "budget")]


def test_sufficiency_states() -> None:
    assert (
        sufficiency_for(anchors_resolved=True, mandatory_omitted=False, any_items=True)
        is Sufficiency.SUFFICIENT
    )
    assert (
        sufficiency_for(anchors_resolved=True, mandatory_omitted=True, any_items=True)
        is Sufficiency.PARTIAL
    )
    assert (
        sufficiency_for(anchors_resolved=False, mandatory_omitted=False, any_items=True)
        is Sufficiency.PARTIAL
    )
    assert (
        sufficiency_for(anchors_resolved=False, mandatory_omitted=False, any_items=False)
        is Sufficiency.UNKNOWN
    )
    assert (
        sufficiency_for(anchors_resolved=True, mandatory_omitted=False, any_items=False)
        is Sufficiency.BLOCKED
    )


def cand(name: str, rel: str, kind: str, count: int = 0) -> Candidate:
    return Candidate(
        ref_id="src_x", relpath=rel, qualified_name=name, match_kind=kind, lexical_count=count
    )


def test_ranking_exact_anchor_beats_lexical_and_is_deterministic() -> None:
    ranked = rank_candidates(
        [
            cand("other", "b.py", "lexical", 99),
            cand("target", "a.py", "anchor"),
            cand("target", "z.py", "symbol"),
        ]
    )
    assert ranked[0].match_kind == "anchor"
    assert ranked[-1].match_kind == "lexical"


def test_rendering_is_deterministic_and_carries_provenance_container() -> None:
    bundle = ContextBundle(
        workspace_id="ws_1",
        generation=3,
        sufficiency=Sufficiency.SUFFICIENT,
        items=(),
        omitted=(),
        unknown=("unresolved:foo.bar",),
        budget_tokens=100,
        used_estimate_tokens=0,
    )
    first = render_text(bundle)
    assert first == render_text(bundle)
    assert "ws_1" in first and "generation=3" in first and "unresolved:foo.bar" in first


def test_context_request_defaults_bounded_expansion() -> None:
    req = ContextRequest(query="allocate")
    assert req.expand_hops == 2
    assert req.max_candidates == 64
    assert req.budget_tokens is None
