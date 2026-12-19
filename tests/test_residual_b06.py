"""B06 filesystem-security tests (isolated temp workspaces).

Threat model: planted symlinks in the workspace/state tree must fail
closed; Terse never follows them for SQLite, WAL sidecars, blobs, or
purge. An active concurrent mutator is out of model (see ledger).
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from terse.storage import CorruptStoreError, WorkspaceStore


def _ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("x = 1\n", encoding="utf-8")
    return ws


def test_b06_symlinked_state_dir_refused_outside_untouched(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    (ws / ".terse").symlink_to(outside, target_is_directory=True)
    store = WorkspaceStore(ws)
    with pytest.raises(CorruptStoreError):
        store.ensure_schema()
    assert (outside / "keep.txt").read_text() == "keep"
    assert not (outside / "terse.db").exists()


def test_b06_symlinked_db_file_refused(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    store = WorkspaceStore(ws)
    store.ensure_schema()
    victim = tmp_path / "victim.db"
    victim.write_text("VICTIM")
    store.db_path.unlink()
    store.db_path.symlink_to(victim)
    with pytest.raises(CorruptStoreError):
        WorkspaceStore(ws).ensure_schema()
    assert victim.read_text() == "VICTIM"


def test_b06_symlinked_wal_sidecar_refused(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    store = WorkspaceStore(ws)
    store.ensure_schema()
    wal = store.db_path.with_name(store.db_path.name + "-wal")
    if wal.exists() or wal.is_symlink():
        wal.unlink()
    victim = tmp_path / "victim-wal"
    victim.write_text("VICTIM")
    wal.symlink_to(victim)
    with pytest.raises(CorruptStoreError):
        WorkspaceStore(ws).ensure_schema()
    assert victim.read_text() == "VICTIM"


def test_b06_symlinked_blob_subdir_refused(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    store = WorkspaceStore(ws)
    store.ensure_schema()
    import hashlib

    digest = hashlib.sha256(b"planted").hexdigest()
    store.blobs_dir.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "blob-outside"
    outside.mkdir()
    (store.blobs_dir / digest[:2]).symlink_to(outside, target_is_directory=True)
    with pytest.raises(CorruptStoreError):
        store.put_blob(b"planted", ref_id="r", relpath="a.py", expires_at=time.time() + 60)
    assert list(outside.iterdir()) == []
    assert store.get_blob(digest) is None


def test_b06_symlinked_blob_file_not_unlinked_by_purge(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    store = WorkspaceStore(ws)
    store.ensure_schema()
    digest = store.put_blob(b"data", ref_id="r", relpath="a.py", expires_at=100.0)
    path = store.blob_path(digest)
    victim = tmp_path / "victim-blob"
    victim.write_text("VICTIM")
    path.unlink()
    path.symlink_to(victim)
    counts = store.purge_expired(now=200.0, checkpoint_cutoff=0.0)
    assert counts["blobs"] == 0  # symlink is never followed or counted as reclaimed
    assert counts["pending_blobs"] == 1  # unsafe cleanup stays visible
    assert victim.read_text() == "VICTIM"


def test_b06_clear_all_never_descends_symlinked_subdir(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    store = WorkspaceStore(ws)
    store.ensure_schema()
    outside = tmp_path / "outside-tree"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    link = store.db_path.parent / "planted"
    link.symlink_to(outside, target_is_directory=True)
    store.clear_all()
    # R1: the planted link is unrelated, unowned state: it is never followed
    # or deleted, so the state directory stays until a later owned purge.
    assert (outside / "keep.txt").read_text() == "keep"
    assert link.is_symlink()
    assert not store.db_path.exists()


def test_b06_clear_all_symlinked_state_dir_refused(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    outside = tmp_path / "outside-state"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    (ws / ".terse").symlink_to(outside, target_is_directory=True)
    with pytest.raises(CorruptStoreError):
        WorkspaceStore(ws).clear_all()
    assert (outside / "keep.txt").read_text() == "keep"


def test_b06_uninstall_never_rmdirs_through_symlinked_plugin_dir(tmp_path: Path) -> None:
    from terse.installer import install_harness, uninstall_harness

    ws = _ws(tmp_path)
    result = install_harness(ws, "opencode")
    assert not result.conflicts
    plugin_dir = ws / ".opencode" / "plugins" / "terse"
    outside = tmp_path / "plugin-outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    import shutil

    shutil.rmtree(plugin_dir)
    plugin_dir.symlink_to(outside, target_is_directory=True)
    uninstall_harness(ws, "opencode")
    assert (outside / "keep.txt").read_text() == "keep"
    assert plugin_dir.is_symlink()  # link itself left in place, never followed
