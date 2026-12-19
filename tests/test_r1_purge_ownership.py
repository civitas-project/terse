"""R1 F01: a default purge owns only the default database and proven bytes."""

from __future__ import annotations

import shutil
import threading
from pathlib import Path

import pytest

from terse.application import TerseService
from terse.storage import CorruptStoreError, WorkspaceStore

FUTURE = 4102444800.0


def _ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("def f():\n    return 1\n")
    return ws


def _put(service: TerseService, data: bytes, ref: str = "r") -> str:
    return service.store.put_blob(data, ref_id=ref, relpath="x.py", expires_at=FUTURE)


def _service(ws: Path, db: Path | None = None) -> TerseService:
    return TerseService(ws, db_path=db)


def test_default_purge_keeps_nested_database_bytes_and_working_db(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    a = _service(ws)
    a.index()
    da = _put(a, b"A")
    path_a = a.store.blob_path(da)
    nested = ws / ".terse" / "other.db"
    b = _service(ws, nested)
    b.store.ensure_schema()
    db = _put(b, b"B")
    path_b = b.store.blob_path(db)
    assert path_b.read_bytes() == b"B"

    a.purge_all()

    assert nested.is_file()
    assert path_b.read_bytes() == b"B"
    assert not path_a.exists()
    reopened = _service(ws, nested)
    assert reopened.store.get_blob(db) == b"B"
    assert a.store.get_blob(da) is None
    assert a.index().files == 1


def test_reversed_roles_custom_purge_keeps_default_database(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    default = _service(ws)
    kept = _put(default, b"default")
    custom = _service(ws, ws / ".terse" / "other.db")
    custom.store.ensure_schema()
    _put(custom, b"custom")

    custom.purge_all()

    assert (ws / ".terse" / "terse.db").is_file()
    assert default.store.get_blob(kept) == b"default"


@pytest.mark.parametrize("where", ["internal", "external"])
def test_internal_and_external_siblings_survive_default_purge(tmp_path: Path, where: str) -> None:
    ws = _ws(tmp_path)
    a = _service(ws)
    _put(a, b"A")
    parent = ws / ".terse" / "nested" if where == "internal" else tmp_path / "external"
    parent.mkdir(parents=True, exist_ok=True)
    sibling = _service(ws, parent / "b.db")
    sibling.store.ensure_schema()
    digest = _put(sibling, b"B")
    path = sibling.store.blob_path(digest)

    a.purge_all()

    assert path.read_bytes() == b"B"
    assert _service(ws, parent / "b.db").store.get_blob(digest) == b"B"


def test_identical_bytes_stay_with_the_surviving_database(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    a = _service(ws)
    da = _put(a, b"same")
    b = _service(ws, ws / ".terse" / "other.db")
    b.store.ensure_schema()
    db = _put(b, b"same")
    assert da == db
    assert a.store.blob_path(da) != b.store.blob_path(db)
    path_b = b.store.blob_path(db)

    a.purge_all()

    # Shared bytes are kept while the sibling still claims the digest; the
    # default database and its own rows are gone.
    assert not (ws / ".terse" / "terse.db").exists()
    assert path_b.read_bytes() == b"same"
    assert b.store.get_blob(db) == b"same"


def test_legacy_shared_shard_claimed_by_sibling_is_kept(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    b = _service(ws, ws / ".terse" / "other.db")
    b.store.ensure_schema()
    digest = _put(b, b"legacy")
    legacy = ws / ".terse" / "blobs" / digest[:2] / digest
    legacy.parent.mkdir(parents=True)
    b.store.blob_path(digest).replace(legacy)
    assert b.store.get_blob(digest) == b"legacy"
    a = _service(ws)
    _put(a, b"legacy")  # the default database now owns the same digest

    a.purge_all()

    assert legacy.read_bytes() == b"legacy"
    assert b.store.get_blob(digest) == b"legacy"


def test_unowned_legacy_shard_is_never_deleted(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    a = _service(ws)
    _put(a, b"A")
    orphan = ws / ".terse" / "blobs" / "ab" / ("ab" + "0" * 62)
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"ambiguous")

    a.purge_all()

    assert orphan.read_bytes() == b"ambiguous"
    assert not (ws / ".terse" / "terse.db").exists()
    assert (ws / ".terse").is_dir()  # nonempty: never removed


def test_default_only_state_directory_is_removed(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    a = _service(ws)
    a.index()
    _put(a, b"A")

    a.purge_all()

    assert not (ws / ".terse").exists()
    assert a.index().files == 1


def test_purge_refuses_symlinked_database_file_before_mutation(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    victim = tmp_path / "victim.db"
    victim.write_bytes(b"victim")
    (ws / ".terse").mkdir()
    (ws / ".terse" / "terse.db").symlink_to(victim)

    with pytest.raises(CorruptStoreError):
        _service(ws).purge_all()

    assert victim.read_bytes() == b"victim"
    assert (ws / ".terse" / "terse.db").is_symlink()


def test_symlinked_shard_is_refused_and_target_kept(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    a = _service(ws)
    digest = _put(a, b"A")
    shard = a.store.blobs_dir / digest[:2]
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / digest).write_bytes(b"A")
    shutil.rmtree(shard)
    shard.symlink_to(outside, target_is_directory=True)

    with pytest.raises(CorruptStoreError):
        a.purge_all()

    assert (outside / digest).read_bytes() == b"A"
    assert (ws / ".terse" / "terse.db").is_file()


def test_interrupted_cleanup_is_reclaimed_by_purge(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    a = _service(ws)
    digest = _put(a, b"pending")
    with a.store._connect() as conn:
        conn.execute("DELETE FROM blob_refs")
        conn.execute("DELETE FROM blobs")
        conn.execute(
            "INSERT INTO pending_blob_deletions(digest, queued_at) VALUES(?,?)",
            (digest, 0.0),
        )
        conn.commit()

    a.purge_all()

    assert not a.store.blob_path(digest).exists()


def test_concurrent_default_purge_never_deletes_sibling_bytes(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    a = _service(ws)
    _put(a, b"A")
    b = _service(ws, ws / ".terse" / "other.db")
    b.store.ensure_schema()
    produced: list[str] = []
    errors: list[BaseException] = []

    def purge() -> None:
        try:
            a.purge_all()
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    thread = threading.Thread(target=purge)
    thread.start()
    try:
        for index in range(20):
            produced.append(_put(b, f"payload-{index}".encode(), ref=f"r{index}"))
    finally:
        thread.join()
    assert errors == []
    for index, digest in enumerate(produced):
        assert b.store.get_blob(digest) == f"payload-{index}".encode()


def test_default_expiry_never_claims_sibling_legacy_shard(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    b = _service(ws, ws / ".terse" / "other.db")
    b.store.ensure_schema()
    digest = _put(b, b"legacy")
    legacy = ws / ".terse" / "blobs" / digest[:2] / digest
    legacy.parent.mkdir(parents=True)
    b.store.blob_path(digest).replace(legacy)
    a = _service(ws)
    expired = a.store.put_blob(b"expired", ref_id="a", relpath="a.py", expires_at=100.0)
    a.store.blobs_dir.joinpath(expired[:2]).mkdir(parents=True, exist_ok=True)

    a.purge_expired(now=200.0)

    assert legacy.read_bytes() == b"legacy"
    assert b.store.get_blob(digest) == b"legacy"


def test_custom_path_aliasing_the_default_database_has_default_ownership(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    store = WorkspaceStore(ws, db_path=ws / ".terse" / "terse.db")
    store.ensure_schema()
    digest = store.put_blob(b"alias", ref_id="r", relpath="x.py", expires_at=FUTURE)
    assert store.blob_path(digest).read_bytes() == b"alias"

    store.clear_all()

    assert not (ws / ".terse").exists()


def test_custom_symlink_alias_is_refused(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    victim = tmp_path / "victim.db"
    victim.write_bytes(b"victim")
    (ws / ".terse").mkdir()
    alias = ws / ".terse" / "alias.db"
    alias.symlink_to(victim)
    store = WorkspaceStore(ws, db_path=alias)

    with pytest.raises(CorruptStoreError):
        store.clear_all()

    assert victim.read_bytes() == b"victim"
