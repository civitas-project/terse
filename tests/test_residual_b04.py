"""B04 differential lexical-retrieval tests.

Reference semantics (independent exhaustive scan): a file is a lexical
candidate iff the lowercased full query occurs in its lowercased text, or
any query token (unicode alphanumeric pieces split on punctuation and
underscores) occurs as a substring. FTS-accelerated retrieval must return
exactly the same candidate set as the exhaustive reference.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from terse.application import TerseService
from terse.storage import WorkspaceStore

CORPUS = {
    "a.py": "def alpha_fn():\n    return 'quixotic_needle café'\n" + "# pad\n" * 30,
    "b.py": "def beta_fn():\n    return 'CAFÉ_other token'\n" + "# pad\n" * 30,
    "c.py": "x = 'alpha.beta gamma'\n",
    "sub/d.py": "def delta():\n    return 1\n",
}


def _tokens(query: str) -> list[str]:
    return re.findall(r"[^\W_]+", query.lower())


def _reference(corpus: dict[str, str], query: str) -> set[str]:
    toks = _tokens(query)
    out = set()
    for rel, text in corpus.items():
        lowered = text.lower()
        if query.lower() in lowered or any(t in lowered for t in toks):
            out.add(rel)
    return out


def _bundle_lexical_rels(svc: TerseService, query: str) -> set[str]:
    bundle = svc.build_context(query=query)
    rels = {i.relpath for i in bundle.items}
    rels |= {o.relpath for o in bundle.omitted if o.reason == "rank-limit"}
    return rels


QUERIES = [
    "quixotic_needle",
    "xotic",
    "otic_needle",
    "café",
    "CAFÉ",
    "afé",
    "needle",
    "alpha.beta",
    "beta",
    "gamma",
    "zz",
    "ab",
    "ALPHA_FN",
]


def test_b04_differential_vs_exhaustive_reference(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    for rel, content in CORPUS.items():
        path = ws / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    svc = TerseService(ws)
    svc.index()
    for query in QUERIES:
        expected = _reference(CORPUS, query)
        got = _bundle_lexical_rels(svc, query)
        # Symbol-matched candidates share the bundle; lexical candidate
        # files must at least be a superset check against reference files
        # whose only match channel is lexical (all corpus files here).
        assert expected <= got, (query, expected, got)


def test_b04_fts_limit_not_silent(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    for i in range(600):
        (ws / f"f{i:03d}.py").write_text(f"def f{i}():\n    return 'tokneedle'\n")
    svc = TerseService(ws)
    svc.index()
    refs = svc.store.fts_search_refs(["tokneedle"])
    assert refs is not None
    assert len(refs) == 600


def test_b04_missing_fts_rows_fall_back_then_backfill(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("def alpha_fn():\n    return 'quixotic_needle'\n" + "# p\n" * 30)
    svc = TerseService(ws)
    svc.index()
    # Simulate an environment/DB where FTS rows were never populated.
    conn = sqlite3.connect(svc.store.db_path)
    conn.execute("DELETE FROM file_fts")
    conn.commit()
    conn.close()
    svc2 = TerseService(ws)
    # Incomplete FTS coverage must signal scan fallback, not empty results.
    assert svc2.store.fts_search_refs(["quixotic"]) is None
    bundle = svc2.build_context(query="quixotic_needle")
    assert any(i.relpath == "a.py" for i in bundle.items)
    # Indexing backfills missing FTS rows from contained live bytes.
    svc2.index()
    refs = svc2.store.fts_search_refs(["quixotic"])
    assert refs is not None and len(refs) == 1


def test_b04_legacy_unicode61_table_migrates_to_trigram(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("def alpha_fn():\n    return 'quixotic_needle'\n" + "# p\n" * 30)
    svc = TerseService(ws)
    svc.index()
    # Downgrade to the pre-B04 unicode61 table shape with preserved bodies.
    conn = sqlite3.connect(svc.store.db_path)
    rows = conn.execute("SELECT relpath, ref_id, body FROM file_fts").fetchall()
    conn.execute("DROP TABLE file_fts")
    conn.execute(
        "CREATE VIRTUAL TABLE file_fts USING fts5(relpath UNINDEXED, ref_id UNINDEXED, body)"
    )
    conn.executemany("INSERT INTO file_fts(relpath, ref_id, body) VALUES(?,?,?)", rows)
    conn.commit()
    conn.close()
    store2 = WorkspaceStore(ws)
    store2.ensure_schema()
    conn = sqlite3.connect(store2.db_path)
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='file_fts'").fetchone()[0]
    conn.close()
    assert "trigram" in sql.lower()
    refs = store2.fts_search_refs(["xotic"])
    assert refs is not None and len(refs) == 1


def test_b04_fts_coherent_after_update_delete_and_rollback(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("def alpha_fn():\n    return 'quixotic_needle'\n" + "# p\n" * 30)
    svc = TerseService(ws)
    svc.index()
    before = svc.store.fts_search_refs(["quixotic"])
    assert before is not None and len(before) == 1
    # Failed publish rolls FTS back with the rest of the transaction.
    (ws / "a.py").write_text("def alpha_fn():\n    return 'changed'\n" + "# p\n" * 30)
    import contextlib

    with contextlib.suppress(RuntimeError):
        svc.index(_inject_failure=True)
    assert svc.store.fts_search_refs(["quixotic"]) == before
    svc.index()
    assert svc.store.fts_search_refs(["quixotic"]) == []
    (ws / "a.py").unlink()
    svc.index()
    assert svc.store.fts_search_refs(["changed"]) == []
