"""Storage hardening: destructive clear, fresh generation, corrupt metadata."""

from __future__ import annotations

import pytest

from terse.storage import CorruptStoreError, WorkspaceStore


def _ws(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


def test_clear_all_with_external_db_path_keeps_unrelated_entries(tmp_path) -> None:
    ws = _ws(tmp_path)
    shared = tmp_path / "shared-state"
    shared.mkdir()
    (shared / "victim.txt").write_text("keep")
    store = WorkspaceStore(ws, db_path=shared / "terse.db")
    store.ensure_schema()
    digest = store.put_blob(b"blob", ref_id="r", relpath="a.py", expires_at=100.0)
    assert store.blob_path(digest).exists()

    store.clear_all()

    assert (shared / "victim.txt").read_text() == "keep"
    assert shared.is_dir()
    assert not (shared / "terse.db").exists()
    assert not (shared / "blobs").exists()


def test_generation_on_fresh_store_is_zero(tmp_path) -> None:
    assert WorkspaceStore(_ws(tmp_path)).generation() == 0


def test_corrupt_schema_version_is_reported_as_corrupt_store(tmp_path) -> None:
    store = WorkspaceStore(_ws(tmp_path))
    store.ensure_schema()
    with store._connect() as conn:
        conn.execute("UPDATE meta SET value='garbage' WHERE key='schema_version'")
        conn.commit()
    with pytest.raises(CorruptStoreError):
        store.ensure_schema()


def test_purge_all_then_index_again_on_same_service(tmp_path) -> None:
    from terse.application import TerseService

    ws = _ws(tmp_path)
    (ws / "a.py").write_text("def f():\n    return 1\n")
    svc = TerseService(ws)
    svc.index()
    svc.purge_all()
    report = svc.index()
    assert report.files == 1


def test_corrupt_generation_value_reports_corrupt_store(tmp_path) -> None:
    from terse.application import TerseService

    ws = _ws(tmp_path)
    (ws / "a.py").write_text("x = 1\n")
    svc = TerseService(ws)
    svc.index()
    with svc.store._connect() as conn:
        conn.execute("UPDATE meta SET value='garbage' WHERE key='generation'")
        conn.commit()
    assert svc.status()["store"] == "corrupt"


def test_blob_fifo_read_never_blocks(tmp_path) -> None:
    import os
    import subprocess
    import sys
    from pathlib import Path

    ws = _ws(tmp_path)
    digest = "a" * 64
    shard = ws / ".terse" / "blobs" / "aa"
    shard.mkdir(parents=True)
    os.mkfifo(shard / digest)
    code = (
        "from pathlib import Path\n"
        "from terse.storage import WorkspaceStore\n"
        f"print(WorkspaceStore(Path({str(ws)!r})).get_blob({digest!r}))\n"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=10, env=env
    )
    assert proc.stdout.strip() == "None", proc.stderr[-500:]
