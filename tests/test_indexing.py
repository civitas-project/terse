"""Incremental indexing coherence (ARCH §4, AC-02)."""

from terse.application import TerseService
from terse.parsers import parse_file


class SpyParser:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs["relpath"])
        return parse_file(**kwargs)


def make_ws(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("def allocate(n):\n    return n\n")
    (ws / "b.py").write_text("def other():\n    return 1\n")
    return ws


def test_unchanged_sources_not_reparsed(tmp_path) -> None:
    ws = make_ws(tmp_path)
    spy = SpyParser()
    svc = TerseService(ws, parser_fn=spy)
    first = svc.index()
    assert sorted(spy.calls) == ["a.py", "b.py"]
    spy.calls.clear()
    second = svc.index()
    assert spy.calls == []
    assert second.generation == first.generation
    (ws / "b.py").write_text("def other():\n    return 2\n")
    svc.index()
    assert spy.calls == ["b.py"]


def test_edit_delete_rename_invalidate_old_entries(tmp_path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    ref_a = svc.source_ref("a.py")
    assert ref_a is not None
    (ws / "a.py").unlink()
    (ws / "b.py").rename(ws / "renamed.py")
    report = svc.index()
    assert report.removed == 2
    assert svc.source_ref("a.py") is None
    assert svc.source_ref("renamed.py") is not None
    gone = svc.recover(ref_a.ref_id)
    assert gone.status == "not_found"
    assert gone.data is None


def test_missed_watcher_change_seen_on_next_query(tmp_path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    (ws / "a.py").write_text("def allocate(n):\n    return n\n\ndef brand_new():\n    return 7\n")
    bundle = svc.build_context(anchors=("brand_new",))
    bodies = [i.body for i in bundle.items]
    assert any("def brand_new" in b for b in bodies)


def test_concurrent_modification_during_indexing_never_publishes_stale(tmp_path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)

    def mutate_once():
        (ws / "a.py").write_text("def allocate(n):\n    return n * 2\n")

    svc.index(_before_publish=mutate_once)
    ref = svc.source_ref("a.py")
    assert ref is not None
    live = (ws / "a.py").read_bytes()
    from terse.core.information import content_digest

    assert ref.version_digest == content_digest(live)
    result = svc.recover(ref.ref_id)
    assert result.status == "ok"
    assert result.data == live


def test_deterministic_generation_and_order(tmp_path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    r1 = svc.index()
    status1 = svc.status()
    r2 = svc.index()
    assert r2.generation == r1.generation
    assert svc.status()["refs"] == status1["refs"]


def test_race_to_non_utf8_recomputes_encoding(tmp_path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)

    def mutate_once():
        (ws / "a.py").write_bytes(b"def f():\n    return '\xff'\n")

    svc.index(_before_publish=mutate_once)
    _gen, sources, _symbols, _relations = svc.store.load_snapshot()
    row = next(s for s in sources if s.relpath == "a.py")
    assert row.encoding == "bytes"
    assert (
        row.version_digest == __import__("hashlib").sha256((ws / "a.py").read_bytes()).hexdigest()
    )


def test_recover_and_index_do_not_load_the_full_snapshot(tmp_path, monkeypatch) -> None:
    from terse.storage import WorkspaceStore

    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    ref = svc.source_ref("a.py")
    assert ref is not None

    def forbidden(self):
        raise AssertionError("full snapshot loaded on a hot single-source path")

    monkeypatch.setattr(WorkspaceStore, "load_snapshot", forbidden)
    recovered = svc.recover(ref.ref_id)
    assert recovered.status == "ok"
    assert recovered.data == (ws / "a.py").read_bytes()
    assert svc.index().files >= 1
    assert svc.source_ref("a.py") is not None
    from terse.core.lifecycle import Checkpoint

    checkpoint = Checkpoint(
        task_id="t", seq=0, objective="o", changed_refs=((ref.ref_id, ref.version_digest),)
    )
    assert svc.checkpoint_freshness(checkpoint) == []


def test_relocated_workspace_reparses_instead_of_reusing_empty_bytes(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("def allocate(n):\n    return n\n")
    TerseService(ws).index()
    moved = tmp_path / "moved"
    ws.rename(moved)
    svc = TerseService(moved)
    svc.index()
    _gen, sources, symbols, _relations = svc.store.load_snapshot()
    row = next(s for s in sources if s.relpath == "a.py")
    assert (
        row.version_digest
        == __import__("hashlib").sha256((moved / "a.py").read_bytes()).hexdigest()
    )
    assert [s.qualified_name for s in symbols if s.ref_id == row.ref_id] == ["allocate"]


def test_parser_diagnostics_reach_the_index_report(tmp_path) -> None:
    ws = make_ws(tmp_path)
    (ws / "broken.py").write_text("def broken(:\n")
    report = TerseService(ws).index()
    assert any("syntax-error" in d for d in report.diagnostics)
