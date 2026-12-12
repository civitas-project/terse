"""C04: snapshot durability and retention atomicity.

Independent expectations: a successful `put_blob` means the exact bytes are
recoverable; reusing an existing content-addressed file requires verifying it;
garbage collection may never remove bytes that a valid association can still
reference, even across a failed transaction or a concurrent retain.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from terse.storage import CorruptStoreError, WorkspaceStore


def make_store(tmp_path: Path) -> WorkspaceStore:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    store = WorkspaceStore(ws)
    store.ensure_schema()
    return store


def test_c04_reused_blob_is_integrity_verified_and_repaired(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    data = b"durable-original-bytes"
    digest = store.put_blob(data, ref_id="r1", relpath="a.py", expires_at=10_000.0)
    path = store.blob_path(digest)
    path.write_bytes(b"corrupted-in-place!")
    assert store.get_blob(digest) is None  # corruption is visible
    again = store.put_blob(data, ref_id="r2", relpath="b.py", expires_at=10_000.0)
    assert again == digest
    # Retention succeeded, so the exact original must be recoverable.
    assert store.get_blob(digest) == data


def test_c04_failed_retention_transaction_keeps_association_recoverable(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    data = b"transaction-protected-bytes"
    digest = store.put_blob(data, ref_id="r1", relpath="a.py", expires_at=100.0)
    conn = sqlite3.connect(store.db_path)
    conn.execute(
        "CREATE TRIGGER block_blob_delete BEFORE DELETE ON blobs"
        " BEGIN SELECT RAISE(ABORT, 'injected purge failure'); END"
    )
    conn.commit()
    conn.close()
    with pytest.raises(CorruptStoreError):
        store.purge_expired(now=200.0, checkpoint_cutoff=0.0)
    # The transaction rolled back: the association is still valid and its
    # bytes must not have been unlinked ahead of the commit.
    assert store.blob_association(digest, "r1") is not None
    assert store.get_blob(digest) == data


def test_c04_interrupted_gc_leaves_reusable_orphan(tmp_path: Path, monkeypatch) -> None:
    store = make_store(tmp_path)
    data = b"orphaned-but-intact-bytes"
    digest = store.put_blob(data, ref_id="old", relpath="a.py", expires_at=100.0)
    # Simulate a crash after the retention commit, before the unlink.
    monkeypatch.setattr(WorkspaceStore, "_unlink_orphan_blob", lambda self, d: "pending")
    counts = store.purge_expired(now=200.0, checkpoint_cutoff=0.0)
    assert counts["blobs"] == 0
    assert counts["pending_blobs"] == 1  # cleanup stays visible
    assert store.blob_has_valid_association(digest, now=0.0) is False
    assert store.get_blob(digest) == data  # orphan file still intact
    # A later retain verifies and reuses it; recovery is established again.
    store.put_blob(data, ref_id="new", relpath="b.py", expires_at=10_000.0)
    assert store.get_blob(digest) == data
    # The queued deletion is resolved by the next purge, without unlinking.
    monkeypatch.undo()
    counts = store.purge_expired(now=200.0, checkpoint_cutoff=0.0)
    assert counts["pending_blobs"] == 0
    assert store.get_blob(digest) == data


def test_c04_concurrent_purge_and_retain_never_dangle(tmp_path: Path, monkeypatch) -> None:
    store = make_store(tmp_path)
    data = b"concurrently-retained-bytes"
    digest = store.put_blob(data, ref_id="old", relpath="a.py", expires_at=100.0)

    import terse.storage as storage_mod

    real_unlink = storage_mod.os.unlink
    unlink_entered = threading.Event()
    release_unlink = threading.Event()

    def blocking_unlink(name, *args, **kwargs):  # type: ignore[no-untyped-def]
        if name == digest:
            unlink_entered.set()
            assert release_unlink.wait(10)
        return real_unlink(name, *args, **kwargs)

    monkeypatch.setattr(storage_mod.os, "unlink", blocking_unlink)
    errors: list[BaseException] = []

    def purge() -> None:
        try:
            store.purge_expired(now=200.0, checkpoint_cutoff=0.0)
        except BaseException as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    def retain() -> None:
        try:
            store.put_blob(data, ref_id="new", relpath="b.py", expires_at=10_000.0)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    purge_thread = threading.Thread(target=purge)
    purge_thread.start()
    assert unlink_entered.wait(10), "purge did not reach the unlink step"
    retain_thread = threading.Thread(target=retain)
    retain_thread.start()
    release_unlink.set()
    purge_thread.join(10)
    retain_thread.join(10)
    assert not errors
    assert not purge_thread.is_alive() and not retain_thread.is_alive()
    # The retain committed after the purge: bytes must exist again.
    assert store.blob_association(digest, "new") is not None
    assert store.get_blob(digest) == data
