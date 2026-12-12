"""D02: recoverable garbage collection.

Independent expectations: reclamation is durable and restartable. A digest
whose bytes could not be unlinked (crash, permission failure, planted
symlink) stays discoverable, and a later purge finishes the job. No purge
may ever unlink bytes that a valid association still references.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from terse.storage import WorkspaceStore


def make_store(tmp_path: Path) -> WorkspaceStore:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    store = WorkspaceStore(ws)
    store.ensure_schema()
    return store


def forget_blob_rows(store: WorkspaceStore, digest: str) -> None:
    """Simulate a crash after file publication, before association commit."""
    conn = sqlite3.connect(store.db_path)
    conn.execute("DELETE FROM blob_refs WHERE digest=?", (digest,))
    conn.execute("DELETE FROM blobs WHERE digest=?", (digest,))
    conn.commit()
    conn.close()


def test_d02_interrupted_cleanup_is_finished_after_restart(tmp_path: Path, monkeypatch) -> None:
    store = make_store(tmp_path)
    data = b"interrupted-cleanup-bytes"
    digest = store.put_blob(data, ref_id="old", relpath="a.py", expires_at=100.0)
    monkeypatch.setattr(WorkspaceStore, "_unlink_orphan_blob", lambda self, d: False)
    counts = store.purge_expired(now=200.0, checkpoint_cutoff=0.0)
    assert counts["blobs"] == 0
    assert counts["pending_blobs"] == 1
    assert store.get_blob(digest) == data  # bytes still intact
    assert store.pending_blob_deletions() == [digest]

    # Restart: a fresh instance must discover the queued cleanup.
    monkeypatch.undo()
    restarted = WorkspaceStore(store.root)
    counts = restarted.purge_expired(now=200.0, checkpoint_cutoff=0.0)
    assert counts["blobs"] == 1
    assert counts["pending_blobs"] == 0
    assert restarted.get_blob(digest) is None
    assert not restarted.blob_path(digest).exists()


def test_d02_repeated_purge_is_idempotent(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.put_blob(b"idempotent", ref_id="r", relpath="a.py", expires_at=100.0)
    first = store.purge_expired(now=200.0, checkpoint_cutoff=0.0)
    assert first["blobs"] == 1 and first["pending_blobs"] == 0
    second = store.purge_expired(now=200.0, checkpoint_cutoff=0.0)
    assert second["blobs"] == 0 and second["pending_blobs"] == 0


def test_d02_untracked_managed_file_is_reconciled(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    data = b"orphan-without-any-row"
    digest = store.put_blob(data, ref_id="r", relpath="a.py", expires_at=10_000.0)
    forget_blob_rows(store, digest)
    assert store.get_blob(digest) == data
    counts = store.purge_expired(now=0.0, checkpoint_cutoff=0.0)
    assert counts["blobs"] == 1
    assert store.get_blob(digest) is None


def test_d02_valid_association_is_never_reclaimed(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    data = b"still-referenced"
    digest = store.put_blob(data, ref_id="r", relpath="a.py", expires_at=10_000.0)
    counts = store.purge_expired(now=200.0, checkpoint_cutoff=0.0)
    assert counts["blobs"] == 0
    assert store.get_blob(digest) == data


def test_d02_shared_bytes_wait_for_the_last_association(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    data = b"shared-per-association"
    digest = store.put_blob(data, ref_id="a", relpath="a.py", expires_at=100.0)
    store.put_blob(data, ref_id="b", relpath="b.py", expires_at=9_000.0)
    counts = store.purge_expired(now=200.0, checkpoint_cutoff=0.0)
    assert counts["blobs"] == 0
    assert store.blob_association(digest, "a") is None
    assert store.blob_association(digest, "b") is not None
    assert store.get_blob(digest) == data
    counts = store.purge_expired(now=10_000.0, checkpoint_cutoff=0.0)
    assert counts["blobs"] == 1
    assert store.get_blob(digest) is None


def test_d02_reconciliation_is_bounded_and_resumable(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    digests = []
    for i in range(3):
        digest = store.put_blob(
            f"bounded-orphan-{i}".encode(), ref_id=f"r{i}", relpath=f"{i}.py", expires_at=1.0
        )
        forget_blob_rows(store, digest)
        digests.append(digest)
    reclaimed: list[int] = []
    for _ in range(3):
        reclaimed.append(
            store.purge_expired(now=0.0, checkpoint_cutoff=0.0, max_reconcile=1)["blobs"]
        )
    assert reclaimed == [1, 1, 1]
    assert all(store.get_blob(digest) is None for digest in digests)
