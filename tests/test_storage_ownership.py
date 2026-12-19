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


@pytest.mark.parametrize("custom", [False, True])
def test_matching_foreign_file_before_put_blob_preserved(tmp_path: Path, custom: bool) -> None:
    import hashlib

    ws = tmp_path / "ws"
    ws.mkdir()
    store = (
        WorkspaceStore(ws, db_path=tmp_path / "custom" / "a.db") if custom else WorkspaceStore(ws)
    )
    data = b"foreign-matching-data"
    digest = hashlib.sha256(data).hexdigest()
    blob_file = store.blob_path(digest)
    blob_file.parent.mkdir(parents=True, exist_ok=True)
    blob_file.write_bytes(data)

    assert store.put_blob(data, ref_id="r1", relpath="a.py", expires_at=100.0) == digest
    store.purge_expired(now=200.0, checkpoint_cutoff=0.0)
    assert blob_file.read_bytes() == data

    store.clear_all()
    assert blob_file.read_bytes() == data


@pytest.mark.parametrize("custom", [False, True])
def test_non_matching_foreign_file_before_put_blob_refused_and_preserved(
    tmp_path: Path, custom: bool
) -> None:
    import hashlib

    ws = tmp_path / "ws"
    ws.mkdir()
    store = (
        WorkspaceStore(ws, db_path=tmp_path / "custom" / "a.db") if custom else WorkspaceStore(ws)
    )
    data = b"expected-data"
    digest = hashlib.sha256(data).hexdigest()
    blob_file = store.blob_path(digest)
    blob_file.parent.mkdir(parents=True, exist_ok=True)
    blob_file.write_bytes(b"foreign-different")

    with pytest.raises(CorruptStoreError):
        store.put_blob(data, ref_id="r1", relpath="a.py", expires_at=4102444800.0)
    assert blob_file.read_bytes() == b"foreign-different"


def test_replacement_file_different_identity_preserved_across_operations(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    store = WorkspaceStore(ws)
    data = b"owned-data"
    digest = store.put_blob(data, ref_id="r1", relpath="a.py", expires_at=100.0)
    blob_file = store.blob_path(digest)

    # Replace with a new file (different st_ino) at the same path
    tmp_replace = blob_file.with_name("replace.tmp")
    tmp_replace.write_bytes(b"replaced-content")
    tmp_replace.replace(blob_file)

    with pytest.raises(CorruptStoreError):
        store.put_blob(data, ref_id="r1", relpath="a.py", expires_at=4102444800.0)
    assert blob_file.read_bytes() == b"replaced-content"

    store.purge_expired(now=200.0, checkpoint_cutoff=0.0)
    assert blob_file.read_bytes() == b"replaced-content"

    store.clear_all()
    assert blob_file.read_bytes() == b"replaced-content"


def test_null_identity_preserved_on_reclaim_and_clear_all(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    store = WorkspaceStore(ws)
    data = b"legacy-null-id"
    digest = store.put_blob(data, ref_id="r1", relpath="a.py", expires_at=100.0)
    blob_file = store.blob_path(digest)

    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE blob_ownership SET st_dev=NULL, st_ino=NULL WHERE digest=?", (digest,))
        conn.commit()

    store.purge_expired(now=200.0, checkpoint_cutoff=0.0)
    assert blob_file.read_bytes() == data

    store.clear_all()
    assert blob_file.read_bytes() == data


def test_new_publication_replaces_obsolete_generation_identity(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    store = WorkspaceStore(ws)
    data = b"republished-data"
    digest = store.put_blob(data, ref_id="r1", relpath="a.py", expires_at=4102444800.0)
    blob_file = store.blob_path(digest)

    # Simulate obsolete generation identity in blob_ownership and missing file
    blob_file.unlink()
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            "UPDATE blob_ownership SET st_dev=-1, st_ino=-1 WHERE digest=?",
            (digest,),
        )
        conn.commit()

    store.put_blob(data, ref_id="r1", relpath="a.py", expires_at=4102444800.0)
    st = blob_file.stat()
    with sqlite3.connect(store.db_path) as conn:
        row = conn.execute(
            "SELECT st_dev, st_ino FROM blob_ownership WHERE digest=?",
            (digest,),
        ).fetchone()
    assert row == (st.st_dev, st.st_ino)


def test_legacy_v3_blob_ownership_table_before_migration_preserves_blobs(tmp_path: Path) -> None:
    import hashlib

    ws = tmp_path / "ws"
    ws.mkdir()
    store = WorkspaceStore(ws)
    store.ensure_schema()
    data = b"legacy-v3-blob"
    digest = hashlib.sha256(data).hexdigest()
    blob_file = store.blob_path(digest)
    blob_file.parent.mkdir(parents=True, exist_ok=True)
    blob_file.write_bytes(data)

    # Downgrade blob_ownership to legacy v3 schema (digest, created_at only)
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("DROP TABLE blob_ownership")
        conn.execute(
            "CREATE TABLE blob_ownership (digest TEXT PRIMARY KEY, created_at REAL NOT NULL)"
        )
        conn.execute("INSERT INTO blob_ownership(digest, created_at) VALUES(?, 1.0)", (digest,))
        conn.commit()

    store.clear_all()
    assert blob_file.read_bytes() == data


def test_active_writer_temp_preserved_during_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    store, _ = _stores(tmp_path, ws)

    entered = threading.Event()
    release = threading.Event()
    orig_replace = WorkspaceStore._ensure_blob_bytes

    def paused_ensure(self: WorkspaceStore, digest: str, data: bytes, **kwargs: object):
        # Register an active temp and pause before completion
        sub_fd = self._open_blob_subdir(digest, create=True)
        try:
            import os

            fd = os.open(
                ".tmp-active-writer",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=sub_fd,
            )
            st = os.fstat(fd)
            os.close(fd)
            self._owned_temps[(digest[:2], ".tmp-active-writer")] = (st.st_dev, st.st_ino)
            self._active_temps.add((digest[:2], ".tmp-active-writer"))
            entered.set()
            release.wait(timeout=5.0)
        finally:
            self._active_temps.discard((digest[:2], ".tmp-active-writer"))
            os.close(sub_fd)
        return orig_replace(self, digest, data, **kwargs)

    monkeypatch.setattr(WorkspaceStore, "_ensure_blob_bytes", paused_ensure)

    writer = threading.Thread(
        target=lambda: store.put_blob(
            b"concurrent-data", ref_id="r1", relpath="a.py", expires_at=4102444800.0
        )
    )
    writer.start()
    assert entered.wait(timeout=5.0)

    # Stale cleanup must not unlink the active writer's temporary file
    import hashlib

    digest = hashlib.sha256(b"concurrent-data").hexdigest()
    active_tmp = store.blobs_dir / digest[:2] / ".tmp-active-writer"
    assert active_tmp.exists()
    store._clear_owned_blob_root({})
    assert active_tmp.exists()

    release.set()
    writer.join(timeout=5.0)
