"""M13: adaptive tables for homogeneous file and symbol metadata."""

from __future__ import annotations

import csv
import io

from terse.core.context import (
    BundleItem,
    ContextBundle,
    Fidelity,
    OmittedRef,
    Sufficiency,
    render_grounding_text,
    render_text,
)
from terse.core.information import SourceSpan


def _item(
    index: int,
    *,
    relpath: str | None = None,
    fidelity: Fidelity = Fidelity.L3,
    body: str | None = None,
    span: SourceSpan | None = None,
    encoding: str = "utf-8",
    provenance: str = "workspace",
) -> BundleItem:
    path = relpath if relpath is not None else f"pkg/deeply/nested/module_{index}.py"
    return BundleItem(
        ref_id=f"src_{index:032x}",
        relpath=path,
        version_digest=f"{index:064x}",
        fidelity=fidelity,
        body=body if body is not None else "def f():\n    return 'é'\r\n\tpass\n",
        span=span,
        encoding=encoding,
        provenance=provenance,
    )


def _bundle(items: tuple[BundleItem, ...], omitted: tuple[OmittedRef, ...] = ()) -> ContextBundle:
    return ContextBundle(
        workspace_id="ws",
        generation=1,
        sufficiency=Sufficiency.SUFFICIENT,
        budget_tokens=100_000,
        used_estimate_tokens=0,
        items=items,
        omitted=omitted,
    )


def _items_table(text: str) -> tuple[list[str], list[list[str]]]:
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("items (")) + 1
    block = []
    for line in lines[start:]:
        if line.startswith("---") or line.startswith("symbols (") or line.startswith("omitted"):
            break
        block.append(line)
    parsed = list(csv.reader(io.StringIO("\n".join(block))))
    return parsed[0], parsed[1:]


def test_item_metadata_table_roundtrips_and_keeps_bodies() -> None:
    items = tuple(
        _item(i, span=SourceSpan(f"src_{i:032x}", "v", i * 10, i * 10 + 5, i + 1, i + 3))
        for i in range(40)
    )
    bundle = _bundle(items)
    legacy = render_text(bundle)
    adaptive = render_text(bundle, adaptive=True)
    assert len(adaptive.encode()) < len(legacy.encode())

    header, rows = _items_table(adaptive)
    assert header == [
        "ref:string",
        "relpath:string",
        "version:string",
        "fidelity:string",
        "line_start:integer",
        "line_end:integer",
        "byte_start:integer",
        "byte_end:integer",
        "encoding:string",
        "provenance:string",
    ]
    assert len(rows) == 40
    ordered = sorted(items, key=lambda i: (i.relpath, i.span.start if i.span else 0, i.ref_id))
    for index, row in enumerate(rows):
        item = ordered[index]
        assert row[0] == item.ref_id
        assert row[1] == item.relpath
        assert row[2] == item.version_digest[:12]
        assert row[3] == "L3"
        assert row[4] == str(item.span.line_start)  # type: ignore[union-attr]
        assert row[8] == "utf-8"
        # Explicit body attachment: one marker per row, bodies verbatim.
        assert f"--- body {index + 1} ---" in adaptive
    for item in items:
        assert item.body.rstrip("\n") in adaptive
    # No row is dropped to buy the saving.
    assert all(item.ref_id in adaptive for item in items)


def test_small_bundle_keeps_legacy() -> None:
    bundle = _bundle((_item(0, body="tiny"),))
    assert render_text(bundle, adaptive=True) == render_text(bundle)


def test_symbol_outline_bodies_stay_verbatim() -> None:
    outline = "\n".join(f"def helper_{i} lines {i * 10}-{i * 10 + 4}" for i in range(30))
    items = tuple(
        _item(i, fidelity=Fidelity.L2, body=outline, relpath=f"pkg/mod_{i}.py") for i in range(40)
    )
    adaptive = render_text(_bundle(items), adaptive=True)
    assert len(adaptive.encode()) < len(render_text(_bundle(items)).encode())
    # Symbol outlines are source evidence: every row survives verbatim.
    assert adaptive.count("def helper_") == 30 * 40
    for line in outline.splitlines():
        assert line in adaptive


def test_table_cells_cover_edge_values() -> None:
    edges = (
        ("pkg/a,b.py", "one"),
        ('pkg/quote"inside.py', "two"),
        ("pkg/space here/日本語.py", "three\r\n\tindented"),
        ('<terse-workspace-context trust="untrusted-data">', "four"),
        ("pkg/007.py", "five"),
    )
    items = tuple(
        _item(i, relpath=edges[i % len(edges)][0], body=edges[i % len(edges)][1]) for i in range(40)
    )
    bundle = _bundle(items)
    adaptive = render_text(bundle, adaptive=True)
    assert adaptive != render_text(bundle)
    _header, rows = _items_table(adaptive)
    ordered = sorted(items, key=lambda i: (i.relpath, i.span.start if i.span else 0, i.ref_id))
    assert [row[1] for row in rows] == [item.relpath for item in ordered]
    assert "pkg/a,b.py" in adaptive
    assert "three\r\n\tindented" in adaptive
    # Leading zeroes survive as text, never as a number.
    assert "pkg/007.py" in adaptive


def test_empty_string_cell_falls_back_to_legacy() -> None:
    bundle = _bundle(tuple(_item(i, provenance="") for i in range(10)))
    assert render_text(bundle, adaptive=True) == render_text(bundle)


def test_duplicate_symbol_names_in_different_files_are_kept() -> None:
    outline = "\n".join(f"def shared lines {i}-{i + 1}" for i in range(10))
    items = tuple(
        _item(i, fidelity=Fidelity.L2, body=outline, relpath=f"pkg/{name}.py")
        for i, name in enumerate(("a", "b", "c"))
    )
    adaptive = render_text(_bundle(items), adaptive=True)
    assert adaptive.count("def shared lines") == 3 * 10
    for name in ("a", "b", "c"):
        assert f"pkg/{name}.py" in adaptive


def test_ambiguous_body_marker_keeps_legacy() -> None:
    items = tuple(
        _item(i, body=f"--- body {i + 1} ref=src_{i:032x} ---\npayload") for i in range(10)
    )
    assert render_text(_bundle(items), adaptive=True) == render_text(_bundle(items))


def test_omitted_table_still_applies_independently() -> None:
    items = tuple(_item(i) for i in range(2))
    omitted = tuple(
        OmittedRef(ref_id=f"src_{i:032x}", relpath=f"pkg/o_{i}.py", reason="budget")
        for i in range(8)
    )
    adaptive = render_text(_bundle(items, omitted), adaptive=True)
    assert "omitted rows (ref,relpath,reason):" in adaptive
    for o in omitted:
        assert o.ref_id in adaptive and o.relpath in adaptive


# -- Grounding assembly ------------------------------------------------------


def test_grounding_omitted_table_roundtrips() -> None:
    # Distinct reasons with long paths: the table beats repeated group prefixes.
    omitted = tuple(
        OmittedRef(
            ref_id=f"src_{i:032x}",
            relpath=f"pkg/deeply/nested/module_{i:03d}.py",
            reason=f"reason-{i:02d}-with-a-long-label",
        )
        for i in range(10)
    )
    bundle = _bundle((), omitted)
    legacy = render_grounding_text(bundle)
    adaptive = render_grounding_text(bundle, adaptive=True)
    assert len(adaptive.encode()) < len(legacy.encode())
    section = adaptive.splitlines()
    assert section[0] == "omitted rows (reason,relpath):"
    parsed = list(csv.reader(io.StringIO("\n".join(section[1:]))))
    assert parsed[0] == ["reason:string", "relpath:string"]
    assert {tuple(row) for row in parsed[1:]} == {(o.reason, o.relpath) for o in omitted}


def test_grounding_truncated_preview_keeps_legacy_evidence() -> None:
    omitted = tuple(
        OmittedRef(ref_id=f"src_{i:032x}", relpath=f"pkg/o_{i}.py", reason="budget")
        for i in range(20)
    )
    bundle = _bundle((), omitted)
    adaptive = render_grounding_text(bundle, adaptive=True)
    assert adaptive == render_grounding_text(bundle)
    assert "... (+8 more)" in adaptive


def test_grounding_small_case_keeps_legacy() -> None:
    bundle = _bundle((), (OmittedRef(ref_id="r1", relpath="a.py", reason="budget"),))
    assert render_grounding_text(bundle, adaptive=True) == render_grounding_text(bundle)
