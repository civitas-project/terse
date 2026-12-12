"""B05 retention-ownership tests.

Content dedup is shared; authorization/expiry ownership is per
(digest, ref_id) association. Retaining identical bytes under one source
must never renew another source's expired association, and GC may remove
shared bytes only when no valid association remains.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

from terse.application import TerseService
from terse.storage import WorkspaceStore


def _ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("SAME = 1\n", encoding="utf-8")
    (ws / "b.py").write_text("SAME = 1\n", encoding="utf-8")
    return ws


def test_b05_expiry_is_association_specific(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    clock = [1_000_000.0]
    svc = TerseService(ws, snapshot_blobs=True, now_fn=lambda: clock[0])
    svc.index()
    ra = svc.source_ref("a.py")
    rb = svc.source_ref("b.py")
    assert ra is not None and rb is not None
    assert ra.version_digest == rb.version_digest
    # Shorten only A's association expiry.
    digest = ra.version_digest
    conn = sqlite3.connect(svc.store.db_path)
    conn.execute(
        "UPDATE blob_refs SET expires_at=? WHERE digest=? AND ref_id=?",
        (clock[0] + 10, digest, ra.ref_id),
    )
    conn.execute(
        "UPDATE blob_refs SET expires_at=? WHERE digest=? AND ref_id=?",
        (clock[0] + 10_000, digest, rb.ref_id),
    )
    conn.commit()
    conn.close()
    (ws / "a.py").write_text("SAME = 2\n", encoding="utf-8")
    (ws / "b.py").write_text("SAME = 2\n", encoding="utf-8")
    clock[0] += 100  # past A's expiry, within B's
    res_a = svc.recover(ra.ref_id, expected_version=digest)
    assert res_a.status == "expired"
    assert res_a.data is None
    res_b = svc.recover(rb.ref_id, expected_version=digest)
    assert res_b.status == "ok"
    assert res_b.data == b"SAME = 1\n"
    # Direct blob recovery remains available via B's valid association.
    res_direct = svc.recover(f"blob:{digest}")
    assert res_direct.status == "ok"
    # Past both expiries, direct recovery is expired too.
    clock[0] += 20_000
    assert svc.recover(f"blob:{digest}").status == "expired"


def test_b05_repeated_retention_renews_only_its_own_association(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    store = WorkspaceStore(ws)
    store.ensure_schema()
    data = b"shared-bytes"
    store.put_blob(data, ref_id="src_a", relpath="a.py", expires_at=1_000.0)
    store.put_blob(data, ref_id="src_b", relpath="b.py", expires_at=1_000.0)
    store.put_blob(data, ref_id="src_a", relpath="a.py", expires_at=5_000.0)
    svc = TerseService(ws, now_fn=lambda: 2_000.0)
    # Use historical recovery paths bound to each association.
    res_a = svc.recover("src_a", expected_version=_digest(data))
    res_b = svc.recover("src_b", expected_version=_digest(data))
    assert res_a.status == "ok"
    assert res_b.status == "expired"


def _digest(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def test_b05_purge_removes_only_expired_associations(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    store = WorkspaceStore(ws)
    store.ensure_schema()
    data = b"shared-bytes-2"
    digest = store.put_blob(data, ref_id="src_a", relpath="a.py", expires_at=1_000.0)
    store.put_blob(data, ref_id="src_b", relpath="b.py", expires_at=9_000.0)
    svc = TerseService(ws, now_fn=lambda: 2_000.0)
    counts = svc.purge_expired(now=2_000.0)
    assert counts["blobs"] == 0  # shared bytes still required by src_b
    assert store.get_blob(digest) == data
    assert svc.recover("src_b", expected_version=digest).status == "ok"
    # Purged association no longer exists: refusal, and certainly no bytes.
    res_a = svc.recover("src_a", expected_version=digest)
    assert res_a.status in {"expired", "not_found", "unavailable"}
    assert res_a.data is None
    counts = svc.purge_expired(now=10_000.0)
    assert counts["blobs"] == 1  # no valid association remains: GC removes bytes
    assert store.get_blob(digest) is None


def test_b05_v2_database_migrates_with_per_association_expiry(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    store = WorkspaceStore(ws)
    store.ensure_schema()
    data = b"legacy-bytes"
    digest = store.put_blob(data, ref_id="src_a", relpath="a.py", expires_at=4_242.0)
    # Downgrade to v2 shape: drop expires_at from blob_refs, reset version.
    conn = sqlite3.connect(store.db_path)
    conn.execute("ALTER TABLE blob_refs RENAME TO blob_refs_v3")
    conn.execute(
        "CREATE TABLE blob_refs(digest TEXT NOT NULL, ref_id TEXT NOT NULL,"
        " relpath TEXT NOT NULL, PRIMARY KEY(digest, ref_id))"
    )
    conn.execute("INSERT INTO blob_refs SELECT digest, ref_id, relpath FROM blob_refs_v3")
    conn.execute("DROP TABLE blob_refs_v3")
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', '2')")
    conn.commit()
    conn.close()
    store2 = WorkspaceStore(ws)
    store2.ensure_schema()
    conn = sqlite3.connect(store2.db_path)
    version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
    expiry = conn.execute(
        "SELECT expires_at FROM blob_refs WHERE digest=? AND ref_id='src_a'", (digest,)
    ).fetchone()
    conn.close()
    assert version == "3"
    assert expiry is not None and float(expiry[0]) == 4_242.0


def test_b05_concurrent_retention_and_purge_stay_coherent(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    store = WorkspaceStore(ws)
    store.ensure_schema()
    data = b"concurrent-bytes"
    errors: list[Exception] = []

    def retain() -> None:
        try:
            for _i in range(15):
                store.put_blob(
                    data,
                    ref_id="src_a",
                    relpath="a.py",
                    expires_at=time.time() + 10_000,
                )
        except Exception as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(exc)

    def purge() -> None:
        try:
            for _i in range(15):
                store.purge_expired(now=time.time(), checkpoint_cutoff=0.0)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=retain), threading.Thread(target=purge)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors
    digest = _digest(data)
    store.put_blob(data, ref_id="src_a", relpath="a.py", expires_at=time.time() + 10_000)
    assert store.get_blob(digest) == data
