"""D01: generation-consistent retrieval.

The context snapshot, FTS coverage validation and FTS narrowing must all
observe one generation. When a concurrent publication moves the store, the
reader may keep its snapshot or fall back to exhaustive retrieval over
authorized bytes, but it must never silently drop a candidate because FTS
was validated against a different generation than the snapshot.
"""

from __future__ import annotations

from pathlib import Path

from terse.application import TerseService
from terse.storage import WorkspaceStore

BODY_A = "def alpha_fn():\n    return 'quixotic_needle'\n"
BODY_B = "def beta_fn():\n    return 1\n"


def make_ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text(BODY_A, encoding="utf-8")
    (ws / "b.py").write_text(BODY_B, encoding="utf-8")
    return ws


def workspace_id(svc: TerseService) -> str:
    _gen, sources, _syms, _rels = svc.store.load_snapshot()
    return sources[0].workspace_id


def test_d01_context_retrieval_bound_to_snapshot_generation(tmp_path: Path, monkeypatch) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    original = WorkspaceStore.fts_search_refs
    raced = {"done": False}

    def racing(self: WorkspaceStore, terms: list[str], **kwargs: object) -> list[str] | None:
        if not raced["done"]:
            raced["done"] = True
            # Concurrent publication removes a.py from the index between the
            # context snapshot and FTS narrowing. The file itself is still on
            # disk, so exhaustive retrieval can and must still find it.
            self.publish_index(
                workspace_id=workspace_id(svc),
                changed=[],
                removed_relpaths=["a.py"],
            )
        return original(self, terms, **kwargs)

    monkeypatch.setattr(WorkspaceStore, "fts_search_refs", racing)
    bundle = svc.build_context(query="quixotic_needle")
    assert "a.py" in {item.relpath for item in bundle.items}


def test_d01_fts_coverage_and_match_share_one_read_snapshot(tmp_path: Path, monkeypatch) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    generation = svc.store.generation()
    target = svc.source_ref("a.py")
    assert target is not None
    original_coverage = WorkspaceStore._fts_coverage_complete
    raced = {"done": False}

    def racing_coverage(conn) -> bool:  # type: ignore[no-untyped-def]
        result = original_coverage(conn)
        if not raced["done"]:
            raced["done"] = True
            # Publish while the reader is between coverage validation and the
            # MATCH query. A reader bound to one snapshot still sees a.py.
            WorkspaceStore(ws).publish_index(
                workspace_id=workspace_id(svc),
                changed=[],
                removed_relpaths=["a.py"],
            )
        return result

    monkeypatch.setattr(WorkspaceStore, "_fts_coverage_complete", staticmethod(racing_coverage))
    refs = svc.store.fts_search_refs(["quixotic"], expected_generation=generation)
    assert refs is not None
    assert target.ref_id in refs
