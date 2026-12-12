"""C03: FTS coherence with the authorized source snapshot.

Independent expectations: an FTS row may only be trusted when it was
published for the same source identity and version as the snapshot, at a
coherent generation. Anything else must fall back to exhaustive retrieval
over authorized bytes, never to a stale or empty answer.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from terse.application import TerseService
from terse.storage import WorkspaceStore

BODY_V1 = "def alpha_fn():\n    return 'quixotic_needle'\n" + "# p\n" * 30
BODY_V2 = "def alpha_fn():\n    return 'later_needle'\n" + "# p\n" * 30


def make_ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text(BODY_V1, encoding="utf-8")
    return ws


def drop_coverage(store: WorkspaceStore, ref_id: str) -> None:
    conn = sqlite3.connect(store.db_path)
    conn.execute("DELETE FROM fts_coverage WHERE ref_id=?", (ref_id,))
    conn.commit()
    conn.close()


def test_c03_coverage_validated_by_identity_and_version_not_row_count(tmp_path: Path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    ref = svc.source_ref("a.py")
    assert ref is not None
    assert svc.store.fts_search_refs(["quixotic"]) is not None
    # The FTS row still exists (same row count) but its coverage proof is
    # gone, as in a pre-C03 database: retrieval must not trust it.
    drop_coverage(svc.store, ref.ref_id)
    assert svc.store.fts_search_refs(["quixotic"]) is None
    # Revalidation/backfill re-establishes coverage.
    svc.index()
    refs = svc.store.fts_search_refs(["quixotic"])
    assert refs is not None and len(refs) == 1


def test_c03_backfill_bound_to_generation(tmp_path: Path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    ref = svc.source_ref("a.py")
    assert ref is not None
    old_generation = svc.store.generation()
    old_version = ref.version_digest
    (ws / "a.py").write_text(BODY_V2, encoding="utf-8")
    svc.index()
    assert svc.store.generation() > old_generation
    # A stale worker (old generation and old version) cannot write.
    assert (
        svc.store.fts_backfill(
            [(ref.ref_id, "a.py", old_version, "stale quixotic body")],
            expected_generation=old_generation,
        )
        is False
    )
    assert svc.store.fts_search_refs(["quixotic"]) == []
    refs = svc.store.fts_search_refs(["later_needle"])
    assert refs is not None and len(refs) == 1


def test_c03_stale_version_skipped_even_at_current_generation(tmp_path: Path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    ref = svc.source_ref("a.py")
    assert ref is not None
    old_version = ref.version_digest
    (ws / "a.py").write_text(BODY_V2, encoding="utf-8")
    svc.index()
    # Same generation as the current index, but the row was read from the
    # older source version: it must be discarded, not overwrite newer data.
    assert (
        svc.store.fts_backfill(
            [(ref.ref_id, "a.py", old_version, "stale quixotic body")],
            expected_generation=svc.store.generation(),
        )
        is True  # current coverage is already complete
    )
    assert svc.store.fts_search_refs(["quixotic"]) == []
    refs = svc.store.fts_search_refs(["later_needle"])
    assert refs is not None and len(refs) == 1


def test_c03_unavailable_source_leaves_coverage_incomplete(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("chmod ineffective as root")
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    ref = svc.source_ref("a.py")
    assert ref is not None
    drop_coverage(svc.store, ref.ref_id)
    os.chmod(ws / "a.py", 0)
    try:
        # Backfill cannot read verified bytes: coverage must stay incomplete
        # and retrieval must fall back to the authorized exhaustive scan.
        svc.index()
        assert svc.store.fts_search_refs(["quixotic"]) is None
        bundle = svc.build_context(query="quixotic_needle")
        assert any(i.relpath == "a.py" for i in bundle.items) or any(
            "unavailable:a.py" in u for u in bundle.unknown
        )
    finally:
        os.chmod(ws / "a.py", 0o644)
    svc.index()
    refs = svc.store.fts_search_refs(["quixotic"])
    assert refs is not None and len(refs) == 1


def test_c03_rollback_keeps_fts_and_coverage_coherent(tmp_path: Path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    before = svc.store.fts_search_refs(["quixotic"])
    assert before is not None and len(before) == 1
    (ws / "a.py").write_text(BODY_V2, encoding="utf-8")
    with pytest.raises(RuntimeError):
        svc.index(_inject_failure=True)
    # Failed publication rolls back sources, FTS rows and coverage together.
    assert svc.store.fts_search_refs(["quixotic"]) == before
    assert svc.store.fts_search_refs(["later_needle"]) == []
    svc.index()
    assert svc.store.fts_search_refs(["quixotic"]) == []


def test_c03_restart_revalidates_coverage(tmp_path: Path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    restarted = WorkspaceStore(ws)
    refs = restarted.fts_search_refs(["quixotic"])
    assert refs is not None and len(refs) == 1


def test_c03_fts_availability_transition_backfills(tmp_path: Path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    svc.store.ensure_schema()
    svc.store._fts_ok = False  # simulate a platform without FTS5/trigram
    (ws / "a.py").write_text(BODY_V2, encoding="utf-8")
    svc.index()  # publishes without FTS rows
    assert svc.store.fts_search_refs(["later_needle"]) is None
    # Transition back into an FTS-capable environment (restart re-probes).
    svc2 = TerseService(ws)
    assert svc2.store.fts_search_refs(["later_needle"]) is None  # not yet reconciled
    svc2.index()
    refs = svc2.store.fts_search_refs(["later_needle"])
    assert refs is not None and len(refs) == 1


def test_c03_legacy_table_migration_marks_coverage_unproven(tmp_path: Path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    conn = sqlite3.connect(svc.store.db_path)
    rows = conn.execute("SELECT relpath, ref_id, body FROM file_fts").fetchall()
    conn.execute("DROP TABLE file_fts")
    conn.execute(
        "CREATE VIRTUAL TABLE file_fts USING fts5(relpath UNINDEXED, ref_id UNINDEXED, body)"
    )
    conn.executemany("INSERT INTO file_fts(relpath, ref_id, body) VALUES(?,?,?)", rows)
    conn.execute("DROP TABLE fts_coverage")
    conn.commit()
    conn.close()
    store2 = WorkspaceStore(ws)
    store2.ensure_schema()
    # The migrated legacy rows are preserved but unproven until backfill.
    assert store2.fts_search_refs(["xotic"]) is None
    svc2 = TerseService(ws)
    svc2.index()
    refs = store2.fts_search_refs(["xotic"])
    assert refs is not None and len(refs) == 1


def test_c03_non_utf8_bodies_match_reference_decoding(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "bin.py").write_bytes(b"x = 'binary_needle'\n# \xff\xfe\n")
    svc = TerseService(ws)
    svc.index()
    # The exhaustive reference decodes with errors='replace'; narrowing must
    # not exclude a source whose text still contains the token.
    refs = svc.store.fts_search_refs(["binary_needle"])
    assert refs is not None and len(refs) == 1
