"""M33-M40 storage ownership: a custom database owns only its own artifacts."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from terse.application import TerseService
from terse.storage import CorruptStoreError, WorkspaceStore


def _stores(root: Path, ws: Path) -> tuple[WorkspaceStore, WorkspaceStore]:
    shared = root / "shared"
    shared.mkdir(exist_ok=True)
    a, b = (WorkspaceStore(ws, db_path=shared / name) for name in ("a.db", "b.db"))
    for store in (a, b):
        store.ensure_schema()
    return a, b


def _reopen(store: WorkspaceStore) -> WorkspaceStore:
    return WorkspaceStore(store.root, db_path=store.db_path)


def test_clear_all_keeps_other_database_with_identical_bytes(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    a, b = _stores(tmp_path, ws)
    da = a.put_blob(b"same", ref_id="a", relpath="a.py", expires_at=4102444800.0)
    db = b.put_blob(b"same", ref_id="b", relpath="b.py", expires_at=4102444800.0)
    assert da == db and a.blob_path(da) != b.blob_path(db)
    unrelated = a.db_path.parent / "blobs" / "keep.txt"
    unrelated.write_text("keep")

    a.clear_all()

    assert not a.blob_path(da).exists()
    assert not a.db_path.exists()
    assert b.blob_path(db).read_bytes() == b"same"
    assert unrelated.read_text() == "keep"
    reopened = _reopen(b)
    assert reopened.get_blob(db) == b"same"
    with sqlite3.connect(reopened.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM blob_refs").fetchone()[0] == 1


def test_clear_all_keeps_other_database_both_orders(tmp_path) -> None:
    for order in (("a", "b"), ("b", "a")):
        root = tmp_path / "-".join(order)
        ws = root / "ws"
        ws.mkdir(parents=True)
        stores = {name: WorkspaceStore(ws, db_path=root / f"{name}.db") for name in "ab"}
        for store in stores.values():
            store.ensure_schema()
        digests = {
            name: stores[name].put_blob(
                f"payload-{name}".encode(),
                ref_id=name,
                relpath=f"{name}.py",
                expires_at=4102444800.0,
            )
            for name in order
        }
        first, second = (stores[name] for name in order)
        first.clear_all()
        assert second.get_blob(digests[order[1]]) == f"payload-{order[1]}".encode()
        assert second.db_path.exists()


def test_expiry_is_isolated_between_databases(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    a, b = _stores(tmp_path, ws)
    expired = a.put_blob(b"expired", ref_id="a", relpath="a.py", expires_at=100.0)
    kept = b.put_blob(b"kept", ref_id="b", relpath="b.py", expires_at=4102444800.0)
    a.purge_expired(now=200.0, checkpoint_cutoff=0.0)
    assert b.blob_path(kept).is_file()
    assert b.get_blob(kept) == b"kept"
    assert not a.blob_path(expired).exists()


def test_legacy_shared_blob_recovers_but_is_never_deleted(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    a, _b = _stores(tmp_path, ws)
    digest = a.put_blob(b"legacy", ref_id="a", relpath="a.py", expires_at=100.0)
    legacy = a.db_path.parent / "blobs" / digest[:2] / digest
    legacy.parent.mkdir(parents=True, exist_ok=True)
    a.blob_path(digest).replace(legacy)

    assert a.get_blob(digest) == b"legacy"
    a.purge_expired(now=200.0, checkpoint_cutoff=0.0)

    assert legacy.read_bytes() == b"legacy"


def test_clear_all_refuses_symlinked_namespace_and_keeps_target(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    a, _b = _stores(tmp_path, ws)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    a.blobs_dir.parent.mkdir(parents=True, exist_ok=True)
    a.blobs_dir.symlink_to(outside, target_is_directory=True)

    # R1: unsafe ambiguity is refused explicitly before any mutation.
    with pytest.raises(CorruptStoreError):
        a.clear_all()

    assert (outside / "keep.txt").read_text() == "keep"
    assert a.db_path.exists()


def test_concurrent_clear_and_put_keep_other_database(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    a, b = _stores(tmp_path, ws)
    digest = b.put_blob(b"survives", ref_id="b", relpath="b.py", expires_at=4102444800.0)
    errors: list[BaseException] = []

    def clear() -> None:
        try:
            a.clear_all()
        except BaseException as exc:  # pragma: no cover - failure is reported below
            errors.append(exc)

    thread = threading.Thread(target=clear)
    thread.start()
    second = b.put_blob(b"survives-2", ref_id="b2", relpath="c.py", expires_at=4102444800.0)
    thread.join()
    assert errors == []
    assert b.get_blob(digest) == b"survives"
    assert b.get_blob(second) == b"survives-2"


def test_interrupted_write_temporary_is_removed_only_inside_namespace(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    a, _b = _stores(tmp_path, ws)
    digest = a.put_blob(b"data", ref_id="a", relpath="a.py", expires_at=4102444800.0)
    shard = a.blobs_dir / digest[:2]
    temporary = shard / ".tmp-interrupted"
    temporary.write_bytes(b"partial")
    unrelated = a.db_path.parent / "blobs" / "other-db-shard"
    unrelated.mkdir()
    (unrelated / "keep").write_text("keep")

    a.clear_all()

    assert temporary.exists()
    assert (unrelated / "keep").read_text() == "keep"


def test_proven_interrupted_write_temporary_is_removed(tmp_path, monkeypatch) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    a, _b = _stores(tmp_path, ws)
    shard = a.blobs_dir / "ab"
    shard.mkdir(parents=True, exist_ok=True)
    proven = shard / ".tmp-0123456789abcdef"
    proven.write_bytes(b"partial")
    st = proven.stat()
    a._owned_temps[("ab", proven.name)] = (st.st_dev, st.st_ino)
    a.put_blob(b"data", ref_id="a", relpath="a.py", expires_at=4102444800.0)

    a.clear_all()

    assert not proven.exists()


def test_default_store_keeps_its_state_directory_behavior(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("def f():\n    return 1\n")
    service = TerseService(ws)
    assert service.store.blobs_dir == ws / ".terse" / "blobs"
    service.index()
    service.purge_all()
    assert not (ws / ".terse").exists()
    assert service.index().files == 1
