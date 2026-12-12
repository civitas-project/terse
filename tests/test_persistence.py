"""SQLite persistence, checkpoints, corruption, concurrency (ARCH §6)."""

import sqlite3
import threading
import time

import pytest

from terse.application import TerseService
from terse.core.lifecycle import Checkpoint
from terse.storage import CorruptStoreError, WorkspaceStore


def make_ws(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("def allocate(n):\n    return n\n")
    return ws


def test_restart_recovers_index_and_checkpoint(tmp_path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    report = svc.index()
    assert report.generation >= 1
    svc.save_checkpoint(
        Checkpoint(
            task_id="t1",
            seq=0,
            objective="fix allocate",
            constraints=("no API change",),
            pending=("run tests",),
            next_step="run tests",
            created_at=time.time(),
        )
    )
    # simulated restart: brand-new service/store objects on same workspace
    svc2 = TerseService(ws)
    status = svc2.status()
    assert status["sources"] == 1
    restored = svc2.restore_checkpoint("t1")
    assert restored is not None
    assert restored.objective == "fix allocate"
    assert restored.seq >= 1


def test_checkpoint_supersession_and_stale_refs(tmp_path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    ref = svc.status()["refs"][0]
    svc.save_checkpoint(
        Checkpoint(
            task_id="t",
            seq=0,
            objective="one",
            changed_refs=((ref, "0" * 64),),
            created_at=time.time(),
        )
    )
    svc.save_checkpoint(
        Checkpoint(
            task_id="t",
            seq=0,
            objective="two",
            changed_refs=((ref, "0" * 64),),
            created_at=time.time(),
        )
    )
    restored = svc.restore_checkpoint("t")
    assert restored.objective == "two"
    stale = svc.checkpoint_freshness(restored)
    assert stale == [ref]  # recorded digest no longer matches live source


def test_expired_checkpoint_and_purge(tmp_path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    old = time.time() - 40 * 86400
    svc.save_checkpoint(Checkpoint(task_id="old", seq=0, objective="old", created_at=old))
    assert svc.restore_checkpoint("old") is None  # expired: unavailable, not served
    counts = svc.purge_expired(now=time.time())
    assert counts["checkpoints"] == 1


def test_corrupt_store_reported_not_silent_success(tmp_path) -> None:
    ws = make_ws(tmp_path)
    store = WorkspaceStore(ws)
    db = store.db_path
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"not a sqlite database at all" * 100)
    svc = TerseService(ws)
    status = svc.status()
    assert status["store"] == "corrupt"
    with pytest.raises(CorruptStoreError):
        svc.index()


def test_injected_transaction_failure_rolls_back(tmp_path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    first = svc.index()
    (ws / "a.py").write_text("def allocate(n):\n    return n + 1\n")
    with pytest.raises(RuntimeError):
        svc.index(_inject_failure=True)
    # old generation still coherent: status works, generation unchanged
    assert svc.status()["generation"] == first.generation


def test_concurrent_readers_during_write(tmp_path) -> None:
    ws = make_ws(tmp_path)
    (ws / "b.py").write_text("def other():\n    return 1\n")
    svc = TerseService(ws)
    svc.index()
    errors: list[Exception] = []
    results: list[int] = []

    def reader() -> None:
        try:
            for _ in range(15):
                results.append(svc.status()["generation"])
        except Exception as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(exc)

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for t in threads:
        t.start()
    for i in range(5):
        (ws / "b.py").write_text(f"def other():\n    return {i}\n")
        svc.index()
    for t in threads:
        t.join(timeout=30)
    assert errors == []
    assert results  # readers observed coherent generations


def test_cross_workspace_checkpoint_isolation(tmp_path) -> None:
    ws1 = make_ws(tmp_path)
    ws2 = tmp_path / "other"
    ws2.mkdir()
    (ws2 / "x.py").write_text("def x():\n    pass\n")
    s1, s2 = TerseService(ws1), TerseService(ws2)
    s1.index()
    s2.index()
    s1.save_checkpoint(Checkpoint(task_id="t", seq=0, objective="ws1 only", created_at=time.time()))
    assert s2.restore_checkpoint("t") is None


def test_blob_snapshot_survives_and_detects_corruption(tmp_path) -> None:
    ws = make_ws(tmp_path)
    store = WorkspaceStore(ws)
    digest = store.put_blob(
        b"exact-original", ref_id="src_x", relpath="a.py", expires_at=time.time() + 3600
    )
    assert store.get_blob(digest) == b"exact-original"
    # corrupt the blob file on disk: digest verification must refuse it
    blob_path = store.blob_path(digest)
    blob_path.write_bytes(b"tampered!")
    assert store.get_blob(digest) is None


def test_sqlite_file_has_expected_tables(tmp_path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    conn = sqlite3.connect(WorkspaceStore(ws).db_path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert {"sources", "symbols", "relations", "checkpoints", "blobs", "meta"} <= tables
