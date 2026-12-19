"""Per-workspace SQLite persistence.

One database per authorized workspace under `<workspace>/.terse/`, plus
optional content-addressed blob snapshots. Writes are single short
transactions (`BEGIN IMMEDIATE`); readers use owned connections and observe
one coherent generation. A failed publish rolls back: new metadata is never
paired with old spans.

Filesystem threat model (B06): the workspace tree may contain hostile
symlinks (checked-out repositories, other agents, tool output). Terse
guarantees that state operations never follow symlinked components at or
below the state anchor (the workspace root for the default layout):
SQLite/WAL sidecars are verified through a dirfd/O_NOFOLLOW walk before
connecting and re-checked via `PRAGMA database_list` after; blobs are
written and read dirfd-relatively with digest verification; purge/delete
unlink dirfd-relatively and never descend into symlinked directories. A
planted symlink fails closed (`CorruptStoreError`) instead of redirecting
reads or writes outside the workspace. NOT guaranteed: an active attacker
concurrently swapping path components while Terse runs (SQLite opens by
path, so a swap between verification and `sqlite3.connect` cannot be
excluded by userspace alone); the workspace root path and ancestors above
the state anchor are operator-trusted identity anchored at construction.
Guarantees require POSIX `dir_fd`/`O_NOFOLLOW` primitives.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import stat as stat_module
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from terse.core.information import Relation, SourceSpan, SymbolRecord
from terse.core.lifecycle import Checkpoint

SCHEMA_VERSION = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sources (
    ref_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    relpath TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    version_digest TEXT NOT NULL,
    encoding TEXT NOT NULL,
    parser_name TEXT NOT NULL,
    parser_version TEXT NOT NULL,
    size INTEGER NOT NULL,
    stat_ino INTEGER,
    stat_mtime_ns INTEGER,
    stat_ctime_ns INTEGER,
    trust TEXT NOT NULL DEFAULT 'workspace',
    generation INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS symbols (
    symbol_id TEXT PRIMARY KEY,
    ref_id TEXT NOT NULL REFERENCES sources(ref_id) ON DELETE CASCADE,
    qualified_name TEXT NOT NULL,
    kind TEXT NOT NULL,
    language TEXT NOT NULL,
    parser_version TEXT NOT NULL,
    span_start INTEGER NOT NULL, span_end INTEGER NOT NULL,
    line_start INTEGER NOT NULL, line_end INTEGER NOT NULL,
    sig_start INTEGER, sig_end INTEGER, sig_line_start INTEGER, sig_line_end INTEGER,
    generation INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(qualified_name);
CREATE INDEX IF NOT EXISTS idx_symbols_ref ON symbols(ref_id);
CREATE TABLE IF NOT EXISTS relations (
    from_id TEXT NOT NULL,
    to_name TEXT NOT NULL,
    to_id TEXT,
    kind TEXT NOT NULL,
    confidence TEXT NOT NULL,
    provenance TEXT NOT NULL,
    generation INTEGER NOT NULL,
    PRIMARY KEY (from_id, to_name, kind, provenance)
);
CREATE TABLE IF NOT EXISTS checkpoints (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    objective TEXT NOT NULL,
    constraints_json TEXT NOT NULL DEFAULT '[]',
    decisions_json TEXT NOT NULL DEFAULT '[]',
    changed_refs_json TEXT NOT NULL DEFAULT '[]',
    pending_json TEXT NOT NULL DEFAULT '[]',
    failures_json TEXT NOT NULL DEFAULT '[]',
    next_step TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    superseded_by INTEGER
);
CREATE TABLE IF NOT EXISTS blobs (
    digest TEXT PRIMARY KEY,
    ref_id TEXT NOT NULL,
    relpath TEXT NOT NULL,
    size INTEGER NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS usage_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    payload_json TEXT NOT NULL,
    recorded_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS blob_refs (
    digest TEXT NOT NULL,
    ref_id TEXT NOT NULL,
    relpath TEXT NOT NULL,
    expires_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (digest, ref_id)
);
CREATE TABLE IF NOT EXISTS capabilities (
    harness TEXT NOT NULL,
    version TEXT NOT NULL,
    surface TEXT NOT NULL,
    operation TEXT NOT NULL,
    state TEXT NOT NULL,
    evidence TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (harness, version, operation)
);
CREATE TABLE IF NOT EXISTS fts_coverage (
    ref_id TEXT PRIMARY KEY,
    version_digest TEXT NOT NULL,
    generation INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_blob_deletions (
    digest TEXT PRIMARY KEY,
    queued_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS blob_ownership (
    digest TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    st_dev INTEGER,
    st_ino INTEGER
);
"""


class CorruptStoreError(RuntimeError):
    """Local state is corrupt or from an unsupported schema version."""


class StaleGenerationError(RuntimeError):
    """A concurrent publisher advanced the generation; caller must retry."""


@dataclass(frozen=True)
class SourceRow:
    ref_id: str
    workspace_id: str
    relpath: str
    kind: str
    version_digest: str
    encoding: str
    parser_name: str
    parser_version: str
    size: int
    generation: int
    stat_ino: int | None = None
    stat_mtime_ns: int | None = None
    stat_ctime_ns: int | None = None


@dataclass(frozen=True)
class ParsedSource:
    ref_id: str
    relpath: str
    kind: str
    version_digest: str
    encoding: str
    parser_name: str
    parser_version: str
    size: int
    symbols: tuple[SymbolRecord, ...] = ()
    relations: tuple[Relation, ...] = ()
    stat_ino: int | None = None
    stat_mtime_ns: int | None = None
    stat_ctime_ns: int | None = None
    body: str = ""  # exact UTF-8 text for FTS; "" when not indexable as text


class WorkspaceStore:
    """Owned-connection SQLite store rooted in one workspace's `.terse` dir."""

    def __init__(self, root: Path, db_path: Path | None = None) -> None:
        self.root = root.resolve()
        self.state_dir = self.root / ".terse"
        default_db = self.state_dir / "terse.db"
        if db_path is None:
            self.db_path = default_db
            self._custom_db = False
        else:
            # Keep the operator's spelling (a final symlink name must stay
            # visible to mutation-time verification), but ownership identity
            # is the resolved database: an explicit path that aliases the
            # default database is the default store, not a private namespace.
            candidate = Path(os.path.abspath(db_path))
            if candidate.resolve() == default_db.resolve():
                self.db_path = default_db
                self._custom_db = False
            else:
                self.db_path = candidate
                self._custom_db = True
        self._owned_temps: dict[tuple[str, str], tuple[int, int]] = {}
        self._active_temps: set[tuple[str, str]] = set()
        self._db_identity = self.db_path.resolve()
        if self._custom_db:
            # A custom database never owns its parent directory. Each database
            # gets an exclusive blob namespace derived from its resolved path,
            # so two databases in one parent cannot delete each other's bytes.
            self._blob_namespace = (
                "db-" + hashlib.sha256(os.fsencode(str(self._db_identity))).hexdigest()[:16]
            )
            self.blobs_dir = self.db_path.parent / "blobs" / self._blob_namespace
        else:
            self._blob_namespace = ""
            self.blobs_dir = self.state_dir / "blobs"
        self._fts_ok: bool | None = None

    # Contained state-directory access
    _DIR_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0)

    def _anchor_parts(self) -> tuple[Path, list[str]]:
        """(anchor, parts) for the state dir; anchor is operator-trusted."""
        parent = self.db_path.parent
        try:
            rel = parent.relative_to(self.root)
        except ValueError:
            return parent, []
        return self.root, [p for p in rel.parts if p not in ("", ".")]

    def _blob_root_parts(self) -> tuple[Path, list[str]]:
        """(anchor, parts) for this database's exclusive blob root."""
        anchor, parts = self._anchor_parts()
        if not self._custom_db:
            return anchor, parts + ["blobs"]
        return anchor, parts + ["blobs", self._blob_namespace]

    def _open_blob_root(self, *, create: bool) -> int:
        anchor, parts = self._blob_root_parts()
        return self._open_contained_dir(anchor, parts, create=create)

    def _open_contained_dir(self, anchor: Path, parts: list[str], *, create: bool) -> int:
        """Dirfd for anchor/parts, O_NOFOLLOW per component below anchor."""
        try:
            fd = os.open(anchor, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except FileNotFoundError:
            anchor.mkdir(parents=True, exist_ok=True)
            fd = os.open(anchor, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            for part in parts:
                try:
                    next_fd = os.open(part, self._DIR_FLAGS, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    os.mkdir(part, 0o700, dir_fd=fd)
                    next_fd = os.open(part, self._DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = next_fd
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _state_dir_fd(self, *, create: bool) -> int:
        anchor, parts = self._anchor_parts()
        return self._open_contained_dir(anchor, parts, create=create)

    @staticmethod
    def _open_subdir(parent_fd: int, name: str, *, create: bool) -> int:
        try:
            return os.open(name, WorkspaceStore._DIR_FLAGS, dir_fd=parent_fd)
        except FileNotFoundError:
            if not create:
                raise
            os.mkdir(name, 0o700, dir_fd=parent_fd)
            return os.open(name, WorkspaceStore._DIR_FLAGS, dir_fd=parent_fd)

    def _verify_db_files(self, state_fd: int) -> None:
        """Refuse symlinked db/sidecar files verified dirfd-relatively."""
        for suffix in ("", "-wal", "-shm", "-journal"):
            name = self.db_path.name + suffix
            try:
                st = os.stat(name, dir_fd=state_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise CorruptStoreError(f"unverifiable state file {name}: {exc}") from exc
            if stat_module.S_ISLNK(st.st_mode):
                raise CorruptStoreError(f"symlinked state file refused: {name}")
            if suffix == "" and not stat_module.S_ISREG(st.st_mode):
                raise CorruptStoreError(f"state database is not a regular file: {name}")

    def _open_blob_subdir(self, digest: str, *, create: bool) -> int:
        blobs_fd = self._open_blob_root(create=create)
        try:
            return self._open_subdir(blobs_fd, digest[:2], create=create)
        finally:
            os.close(blobs_fd)

    # Connections
    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        # B06: verify the state tree dirfd-relatively before SQLite opens
        # anything by path, then confirm SQLite opened the verified file.
        expected = self.db_path if self.db_path.is_absolute() else self.db_path.resolve()
        try:
            state_fd = self._state_dir_fd(create=True)
        except OSError as exc:
            raise CorruptStoreError(f"symlinked or unverifiable state path refused: {exc}") from exc
        try:
            self._verify_db_files(state_fd)
        finally:
            os.close(state_fd)
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(self.db_path, timeout=5.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            try:
                conn.execute("PRAGMA journal_mode = WAL")
            except sqlite3.OperationalError:
                conn.execute("PRAGMA journal_mode = DELETE")
            row = conn.execute("PRAGMA database_list").fetchone()
            if row is not None and row[2] and Path(str(row[2])).resolve() != expected:
                raise CorruptStoreError("database path redirected outside verified state dir")
            yield conn
        except sqlite3.OperationalError as exc:
            errcode = getattr(exc, "sqlite_errorcode", None)
            if (
                errcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                or "locked" in str(exc).lower()
            ):
                raise  # contention is not corruption; callers may retry safely
            raise CorruptStoreError(f"corrupt or unsupported store: {exc}") from exc
        except sqlite3.DatabaseError as exc:
            raise CorruptStoreError(f"corrupt or unsupported store: {exc}") from exc
        finally:
            if conn is not None:
                conn.close()

    def ensure_schema(self) -> None:
        with self._connect() as conn:
            try:
                row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            except sqlite3.OperationalError:
                row = None  # fresh database: the schema does not exist yet
            if row is None:
                conn.executescript(SCHEMA)
                conn.execute(
                    "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
            else:
                try:
                    version = int(row[0])
                except (TypeError, ValueError):
                    raise CorruptStoreError(
                        f"unsupported schema_version {row[0]!r} (expected {SCHEMA_VERSION})"
                    ) from None
                if version == SCHEMA_VERSION:
                    has_ownership = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='blob_ownership'"
                    ).fetchone()
                    if has_ownership is None:
                        conn.executescript(SCHEMA)
                    self._ensure_blob_ownership_columns(conn)
                elif version in (1, 2):
                    # Older stores may lack newer tables: recreate the current
                    # schema before migrating them.
                    conn.executescript(SCHEMA)
                    if version == 1:
                        self._migrate_v1_to_v2(conn)
                    self._migrate_v2_to_v3(conn)
                    self._ensure_blob_ownership_columns(conn)
                else:
                    raise CorruptStoreError(
                        f"unsupported schema_version {row[0]} (expected {SCHEMA_VERSION})"
                    )
            conn.commit()
        if self._fts_ok is None:
            self._probe_fts()

    def _migrate_v1_to_v2(self, conn: sqlite3.Connection) -> None:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(sources)").fetchall()}
        for name in ("stat_ino", "stat_mtime_ns", "stat_ctime_ns"):
            if name not in cols:
                conn.execute(f"ALTER TABLE sources ADD COLUMN {name} INTEGER")
        conn.execute(
            "INSERT OR IGNORE INTO blob_refs(digest, ref_id, relpath)"
            " SELECT digest, ref_id, relpath FROM blobs"
        )
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('schema_version', '2')"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        )

    def _migrate_v2_to_v3(self, conn: sqlite3.Connection) -> None:
        # B05: retention/authorization expiry becomes association-specific.
        # Backfill each association's expiry from the legacy per-digest
        # blobs row; associations without one start expired (0), which is
        # the safe value. Shared bytes stay in the content-addressed store.
        cols = {r[1] for r in conn.execute("PRAGMA table_info(blob_refs)").fetchall()}
        if "expires_at" not in cols:
            conn.execute("ALTER TABLE blob_refs ADD COLUMN expires_at REAL NOT NULL DEFAULT 0")
        conn.execute(
            "UPDATE blob_refs SET expires_at="
            " COALESCE((SELECT expires_at FROM blobs WHERE blobs.digest=blob_refs.digest), 0)"
            " WHERE expires_at IS NULL OR expires_at=0"
        )
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('schema_version', ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(SCHEMA_VERSION),),
        )

    def _ensure_blob_ownership_columns(self, conn: sqlite3.Connection) -> None:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(blob_ownership)").fetchall()}
        if "st_dev" not in cols:
            conn.execute("ALTER TABLE blob_ownership ADD COLUMN st_dev INTEGER")
        if "st_ino" not in cols:
            conn.execute("ALTER TABLE blob_ownership ADD COLUMN st_ino INTEGER")

    _FTS_CREATE = (
        "CREATE VIRTUAL TABLE IF NOT EXISTS {name}"
        " USING fts5(relpath UNINDEXED, ref_id UNINDEXED, body,"
        " tokenize='trigram case_sensitive 0')"
    )
    # The coverage table is owned by the FTS subsystem: it is recreated with
    # the FTS table so a legacy/partial store cannot leave search unbackfillable.
    _FTS_COVERAGE_CREATE = (
        "CREATE TABLE IF NOT EXISTS fts_coverage ("
        "ref_id TEXT PRIMARY KEY, version_digest TEXT NOT NULL, generation INTEGER NOT NULL)"
    )

    def _probe_fts(self) -> None:
        try:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(self._FTS_COVERAGE_CREATE)
                row = conn.execute("SELECT sql FROM sqlite_master WHERE name='file_fts'").fetchone()
                if row is None:
                    conn.execute(self._FTS_CREATE.format(name="file_fts"))
                elif "trigram" not in str(row[0]).lower():
                    # Pre-B04 unicode61 table: prefix matching cannot prove
                    # substring recall. Migrate in place, preserving bodies
                    # (lowercased in Python for Unicode-aware folding):
                    # trigram search then proves the substring superset.
                    bodies = conn.execute("SELECT relpath, ref_id, body FROM file_fts").fetchall()
                    conn.execute("DROP TABLE file_fts")
                    conn.execute(self._FTS_CREATE.format(name="file_fts"))
                    conn.executemany(
                        "INSERT INTO file_fts(relpath, ref_id, body) VALUES(?,?,?)",
                        [(r[0], r[1], str(r[2]).lower()) for r in bodies],
                    )
                conn.commit()
            self._fts_ok = True
        except sqlite3.OperationalError:
            self._fts_ok = False  # platform sqlite without FTS5/trigram: scan fallback

    @property
    def fts_available(self) -> bool:
        if self._fts_ok is None:
            self.ensure_schema()
        return bool(self._fts_ok)

    def integrity_ok(self) -> bool:
        try:
            with self._connect() as conn:
                row = conn.execute("PRAGMA integrity_check").fetchone()
                return row is not None and row[0] == "ok"
        except (CorruptStoreError, sqlite3.DatabaseError):
            return False

    def _meta_get(self, conn: sqlite3.Connection, key: str, default: str) -> str:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def generation(self) -> int:
        self.ensure_schema()
        raw = self._meta_get_conn("generation", "0")
        try:
            return int(raw)
        except (TypeError, ValueError):
            raise CorruptStoreError(f"corrupt generation value: {raw!r}") from None

    def _meta_get_conn(self, key: str, default: str) -> str:
        with self._connect() as conn:
            return self._meta_get(conn, key, default)

    # Index publication
    def load_sources(self) -> dict[str, SourceRow]:
        self.ensure_schema()
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM sources ORDER BY relpath").fetchall()
        return {row["relpath"]: self._row_source(row) for row in rows}

    def sources_with_generation(self) -> tuple[int, dict[str, SourceRow]]:
        """Generation and sources from one coherent read (no symbols/relations)."""
        self.ensure_schema()
        with self._connect() as conn:
            conn.execute("BEGIN")
            try:
                generation = int(self._meta_get(conn, "generation", "0"))
                rows = conn.execute("SELECT * FROM sources ORDER BY relpath").fetchall()
                return generation, {row["relpath"]: self._row_source(row) for row in rows}
            finally:
                conn.rollback()

    def source_by_ref_id(self, ref_id: str) -> SourceRow | None:
        """One source identity by ref, without materializing the snapshot."""
        self.ensure_schema()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM sources WHERE ref_id=?", (ref_id,)).fetchone()
        return self._row_source(row) if row is not None else None

    @staticmethod
    def _row_source(row: sqlite3.Row) -> SourceRow:
        return SourceRow(
            ref_id=row["ref_id"],
            workspace_id=row["workspace_id"],
            relpath=row["relpath"],
            kind=row["kind"],
            version_digest=row["version_digest"],
            encoding=row["encoding"],
            parser_name=row["parser_name"],
            parser_version=row["parser_version"],
            size=row["size"],
            generation=row["generation"],
            stat_ino=row["stat_ino"],
            stat_mtime_ns=row["stat_mtime_ns"],
            stat_ctime_ns=row["stat_ctime_ns"],
        )

    def publish_index(
        self,
        *,
        workspace_id: str,
        changed: list[ParsedSource],
        removed_relpaths: list[str],
        base_generation: int | None = None,
        _inject_failure: bool = False,
    ) -> int:
        """Atomically publish changed sources; returns the generation.

        No-op changes keep the current generation. Injected failure raises
        inside the transaction and rolls everything back. When
        `base_generation` is given, a concurrent publisher advancing the
        generation first causes `StaleGenerationError` instead of a silent
        stale overwrite (IDX-3); the caller retries from a fresh snapshot.
        """
        if not changed and not removed_relpaths:
            return self.generation()
        self.ensure_schema()
        with self._connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                current = int(self._meta_get(conn, "generation", "0"))
                if base_generation is not None and current != base_generation:
                    raise StaleGenerationError(
                        f"generation advanced {base_generation} -> {current} during indexing"
                    )
                new_generation = current + 1
                # Drop relations owned by replaced/removed sources first, so a
                # republished symbol_id can never inherit stale relations.
                affected_refs: list[str] = []
                for relpath in [*removed_relpaths, *(s.relpath for s in changed)]:
                    row = conn.execute(
                        "SELECT ref_id FROM sources WHERE relpath=?", (relpath,)
                    ).fetchone()
                    if row:
                        affected_refs.append(row["ref_id"])
                for ref_id in affected_refs:
                    conn.execute(
                        "DELETE FROM relations WHERE from_id IN"
                        " (SELECT symbol_id FROM symbols WHERE ref_id=?)"
                        " OR to_id IN (SELECT symbol_id FROM symbols WHERE ref_id=?)"
                        " OR from_id LIKE ?",
                        (ref_id, ref_id, f"{ref_id}:%"),
                    )
                    if self._fts_ok:
                        conn.execute("DELETE FROM file_fts WHERE ref_id=?", (ref_id,))
                        conn.execute("DELETE FROM fts_coverage WHERE ref_id=?", (ref_id,))
                for relpath in removed_relpaths:
                    conn.execute("DELETE FROM sources WHERE relpath=?", (relpath,))
                for source in changed:
                    conn.execute("DELETE FROM sources WHERE relpath=?", (source.relpath,))
                    conn.execute(
                        "INSERT INTO sources(ref_id, workspace_id, relpath, kind,"
                        " version_digest, encoding, parser_name, parser_version, size,"
                        " stat_ino, stat_mtime_ns, stat_ctime_ns,"
                        " generation) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            source.ref_id,
                            workspace_id,
                            source.relpath,
                            source.kind,
                            source.version_digest,
                            source.encoding,
                            source.parser_name,
                            source.parser_version,
                            source.size,
                            source.stat_ino,
                            source.stat_mtime_ns,
                            source.stat_ctime_ns,
                            new_generation,
                        ),
                    )
                    if self._fts_ok:
                        conn.execute(
                            "INSERT INTO file_fts(relpath, ref_id, body) VALUES(?,?,?)",
                            (source.relpath, source.ref_id, source.body.lower()),
                        )
                        conn.execute(
                            "INSERT INTO fts_coverage(ref_id, version_digest, generation)"
                            " VALUES(?,?,?) ON CONFLICT(ref_id) DO UPDATE SET"
                            " version_digest=excluded.version_digest,"
                            " generation=excluded.generation",
                            (source.ref_id, source.version_digest, new_generation),
                        )
                    for symbol in source.symbols:
                        span = symbol.span
                        sig = symbol.signature_span
                        conn.execute(
                            "INSERT INTO symbols(symbol_id, ref_id, qualified_name, kind,"
                            " language, parser_version, span_start, span_end, line_start,"
                            " line_end, sig_start, sig_end, sig_line_start, sig_line_end,"
                            " generation) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                symbol.symbol_id,
                                symbol.ref_id,
                                symbol.qualified_name,
                                symbol.kind,
                                symbol.language,
                                symbol.parser_version,
                                span.start,
                                span.end,
                                span.line_start,
                                span.line_end,
                                sig.start if sig else None,
                                sig.end if sig else None,
                                sig.line_start if sig else None,
                                sig.line_end if sig else None,
                                new_generation,
                            ),
                        )
                    for relation in source.relations:
                        conn.execute(
                            "INSERT OR REPLACE INTO relations(from_id, to_name, to_id, kind,"
                            " confidence, provenance, generation) VALUES(?,?,?,?,?,?,?)",
                            (
                                relation.from_id,
                                relation.to_name,
                                relation.to_id,
                                relation.kind,
                                relation.confidence,
                                relation.provenance,
                                new_generation,
                            ),
                        )
                if _inject_failure:
                    raise RuntimeError("injected publish failure")
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES('generation', ?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(new_generation),),
                )
                conn.commit()
                return new_generation
            except BaseException:
                conn.rollback()
                raise

    def load_snapshot(self) -> tuple[int, list[SourceRow], list[SymbolRecord], list[Relation]]:
        """One coherent read: generation + sources + symbols + relations."""
        self.ensure_schema()
        with self._connect() as conn:
            conn.execute("BEGIN")
            raw_generation = self._meta_get(conn, "generation", "0")
            try:
                generation = int(raw_generation)
            except (TypeError, ValueError):
                raise CorruptStoreError(f"corrupt generation value: {raw_generation!r}") from None
            sources = [
                self._row_source(r) for r in conn.execute("SELECT * FROM sources ORDER BY relpath")
            ]
            symbols: list[SymbolRecord] = []
            for r in conn.execute("SELECT * FROM symbols ORDER BY ref_id, span_start"):
                span = SourceSpan(
                    ref_id=r["ref_id"],
                    version_digest="",
                    start=r["span_start"],
                    end=r["span_end"],
                    line_start=r["line_start"],
                    line_end=r["line_end"],
                )
                sig = None
                if r["sig_start"] is not None:
                    sig = SourceSpan(
                        ref_id=r["ref_id"],
                        version_digest="",
                        start=r["sig_start"],
                        end=r["sig_end"],
                        line_start=r["sig_line_start"],
                        line_end=r["sig_line_end"],
                    )
                symbols.append(
                    SymbolRecord(
                        symbol_id=r["symbol_id"],
                        ref_id=r["ref_id"],
                        qualified_name=r["qualified_name"],
                        kind=r["kind"],
                        span=span,
                        language=r["language"],
                        parser_version=r["parser_version"],
                        signature_span=sig,
                    )
                )
            relations = [
                Relation(
                    from_id=r["from_id"],
                    to_name=r["to_name"],
                    to_id=r["to_id"],
                    kind=r["kind"],
                    confidence=r["confidence"],
                    provenance=r["provenance"],
                )
                for r in conn.execute("SELECT * FROM relations")
            ]
            conn.rollback()
        # spans in snapshot carry the source version separately via SourceRow
        by_ref = {s.ref_id: s.version_digest for s in sources}

        def fix(span: SourceSpan) -> SourceSpan:
            return SourceSpan(
                ref_id=span.ref_id,
                version_digest=by_ref.get(span.ref_id, ""),
                start=span.start,
                end=span.end,
                line_start=span.line_start,
                line_end=span.line_end,
            )

        symbols = [
            SymbolRecord(
                symbol_id=s.symbol_id,
                ref_id=s.ref_id,
                qualified_name=s.qualified_name,
                kind=s.kind,
                span=fix(s.span),
                language=s.language,
                parser_version=s.parser_version,
                signature_span=fix(s.signature_span) if s.signature_span else None,
            )
            for s in symbols
        ]
        return generation, sources, symbols, relations

    # FTS lexical retrieval
    def fts_backfill_plan(self) -> tuple[int, list[tuple[str, str, str]]]:
        """(generation, uncovered sources) read from one coherent snapshot.

        The generation and the source/coverage rows come from the same read
        transaction, so a caller can bind its later backfill to exactly the
        snapshot it planned against (D01).
        """
        if not self.fts_available:
            return 0, []
        with self._connect() as conn:
            conn.execute("BEGIN")
            try:
                generation = int(self._meta_get(conn, "generation", "0"))
                sources = conn.execute(
                    "SELECT ref_id, relpath, version_digest, generation FROM sources"
                    " ORDER BY relpath"
                ).fetchall()
                coverage = {
                    str(r["ref_id"]): (str(r["version_digest"]), int(r["generation"]))
                    for r in conn.execute(
                        "SELECT ref_id, version_digest, generation FROM fts_coverage"
                    )
                }
                present = {str(r[0]) for r in conn.execute("SELECT DISTINCT ref_id FROM file_fts")}
                uncovered = [
                    (str(r["ref_id"]), str(r["relpath"]), str(r["version_digest"]))
                    for r in sources
                    if coverage.get(str(r["ref_id"]))
                    != (str(r["version_digest"]), int(r["generation"]))
                    or str(r["ref_id"]) not in present
                ]
                return generation, uncovered
            finally:
                conn.rollback()

    def fts_backfill(
        self, rows: list[tuple[str, str, str, str]], *, expected_generation: int
    ) -> bool:
        """Publish verified backfill rows only for the expected generation.

        Each row is (ref_id, relpath, version_digest, body). A row is written
        only if the source still has that identity and version inside the
        transaction, so stale backfill work can never overwrite a newer index
        entry. Returns whether FTS coverage is complete afterwards.
        """
        if not self.fts_available:
            return False
        with self._connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                current = int(self._meta_get(conn, "generation", "0"))
                if current != expected_generation:
                    conn.rollback()
                    return False
                for ref_id, relpath, version_digest, body in rows:
                    row = conn.execute(
                        "SELECT version_digest, generation FROM sources WHERE ref_id=?",
                        (ref_id,),
                    ).fetchone()
                    if row is None or str(row["version_digest"]) != version_digest:
                        continue  # source changed since it was read
                    conn.execute("DELETE FROM file_fts WHERE ref_id=?", (ref_id,))
                    conn.execute(
                        "INSERT INTO file_fts(relpath, ref_id, body) VALUES(?,?,?)",
                        (relpath, ref_id, body.lower()),
                    )
                    conn.execute(
                        "INSERT INTO fts_coverage(ref_id, version_digest, generation)"
                        " VALUES(?,?,?) ON CONFLICT(ref_id) DO UPDATE SET"
                        " version_digest=excluded.version_digest,"
                        " generation=excluded.generation",
                        (ref_id, version_digest, int(row["generation"])),
                    )
                complete = self._fts_coverage_complete(conn)
                conn.commit()
                return complete
            except BaseException:
                conn.rollback()
                raise

    @staticmethod
    def _fts_coverage_complete(conn: sqlite3.Connection) -> bool:
        sources = conn.execute("SELECT ref_id, version_digest, generation FROM sources").fetchall()
        coverage = {
            str(r["ref_id"]): (str(r["version_digest"]), int(r["generation"]))
            for r in conn.execute("SELECT ref_id, version_digest, generation FROM fts_coverage")
        }
        present = {str(r[0]) for r in conn.execute("SELECT DISTINCT ref_id FROM file_fts")}
        return all(
            coverage.get(str(r["ref_id"])) == (str(r["version_digest"]), int(r["generation"]))
            and str(r["ref_id"]) in present
            for r in sources
        )

    def fts_search_refs(
        self, terms: list[str], *, expected_generation: int | None = None
    ) -> list[str] | None:
        """Ref ids whose trigram FTS body contains any term as a substring.

        Returns None — signalling a full-scan fallback — when FTS5/trigram
        is unavailable, when any term is shorter than one trigram (fewer
        than 3 characters cannot be proven by trigram search), when FTS
        coverage does not match the current source identities and versions,
        or when `expected_generation` no longer matches the store (D01).
        Coverage validation and retrieval run in ONE read transaction, so
        they can never observe different generations. Results are never
        silently truncated: every matching ref is returned (B04).
        """
        if not self.fts_available:
            return None
        if not terms:
            return []
        if any(len(t) < 3 for t in terms):
            return None
        parts = [f'body : "{t.replace(chr(34), chr(34) * 2)}"' for t in terms]
        query = " OR ".join(parts)
        try:
            with self._connect() as conn:
                conn.execute("BEGIN")
                try:
                    current = int(self._meta_get(conn, "generation", "0"))
                    if expected_generation is not None and current != expected_generation:
                        return None  # caller's snapshot moved: exhaustive fallback
                    if not self._fts_coverage_complete(conn):
                        return None  # stale/incomplete coverage: scan fallback
                    rows = conn.execute(
                        "SELECT ref_id FROM file_fts WHERE file_fts MATCH ?"
                        " ORDER BY bm25(file_fts)",
                        (query,),
                    ).fetchall()
                    return [str(r[0]) for r in rows]
                finally:
                    conn.rollback()
        except sqlite3.OperationalError:
            return None  # malformed query against this build: scan fallback

    # Blobs
    def blob_path(self, digest: str) -> Path:
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError(f"invalid blob digest: {digest!r}")
        return self.blobs_dir / digest[:2] / digest

    def blob_associations(self, digest: str) -> list[tuple[str, str]]:
        """All (ref_id, relpath) identities a tracked digest is bound to."""
        self.ensure_schema()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT ref_id, relpath FROM blob_refs WHERE digest=? ORDER BY ref_id",
                (digest,),
            ).fetchall()
        return [(str(r["ref_id"]), str(r["relpath"])) for r in rows]

    def blob_associated_relpath(self, digest: str, ref_id: str) -> str | None:
        """Relpath bound to (digest, ref_id), or None when unassociated."""
        self.ensure_schema()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT relpath FROM blob_refs WHERE digest=? AND ref_id=?",
                (digest, ref_id),
            ).fetchone()
        return str(row["relpath"]) if row else None

    def blob_association(self, digest: str, ref_id: str) -> tuple[str, float] | None:
        """(relpath, expires_at) for one association, else None (B05)."""
        self.ensure_schema()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT relpath, expires_at FROM blob_refs WHERE digest=? AND ref_id=?",
                (digest, ref_id),
            ).fetchone()
        if row is None:
            return None
        return str(row["relpath"]), float(row["expires_at"])

    def blob_has_valid_association(self, digest: str, now: float) -> bool:
        """True when at least one association for digest is unexpired."""
        self.ensure_schema()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM blob_refs WHERE digest=? AND expires_at>?",
                (digest, now),
            ).fetchone()
        return row is not None and int(row[0]) > 0

    def blob_row(self, digest: str) -> tuple[str, str, float] | None:
        """(ref_id, relpath, expires_at) for a tracked blob, else None."""
        self.ensure_schema()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT ref_id, relpath, expires_at FROM blobs WHERE digest=?", (digest,)
            ).fetchone()
        if row is None:
            return None
        return str(row["ref_id"]), str(row["relpath"]), float(row["expires_at"])

    def _unlink_verified_temp(self, sub_fd: int, prefix: str, name: str) -> bool:
        if (prefix, name) in self._active_temps:
            return False
        expected_id = self._owned_temps.get((prefix, name))
        if expected_id is None:
            return False
        try:
            fst = os.stat(name, dir_fd=sub_fd, follow_symlinks=False)
        except OSError:
            return False
        if not stat_module.S_ISREG(fst.st_mode):
            return False
        if (fst.st_dev, fst.st_ino) != expected_id:
            return False
        os.unlink(name, dir_fd=sub_fd)
        self._owned_temps.pop((prefix, name), None)
        return True

    def _ensure_blob_bytes(
        self, digest: str, data: bytes, *, expected_id: tuple[int, int] | None = None
    ) -> tuple[bool, tuple[int, int] | None]:
        """Make the blob file exist with exactly `data`, verifying reuse.

        A pre-existing content-addressed file is reused only after its digest
        is verified; corruption is repaired explicitly from the caller's
        bytes instead of being trusted (C04). The containing directory is
        fsynced so the file entry is durable before any association commits.
        """
        try:
            sub_fd = self._open_blob_subdir(digest, create=True)
        except OSError as exc:
            raise CorruptStoreError(f"symlinked blob path refused: {exc}") from exc
        tmp_name: str | None = None
        created_tmp: str | None = None
        try:
            try:
                st = os.stat(digest, dir_fd=sub_fd, follow_symlinks=False)
            except FileNotFoundError:
                st = None
            if st is not None:
                if stat_module.S_ISLNK(st.st_mode) or not stat_module.S_ISREG(st.st_mode):
                    raise CorruptStoreError("symlinked blob path refused")
                fd = os.open(digest, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=sub_fd)
                with os.fdopen(fd, "rb") as handle:
                    existing = handle.read()
                if hashlib.sha256(existing).hexdigest() == digest:
                    os.fsync(sub_fd)  # entry durable before the association commits
                    return False, None
                if expected_id is None or (st.st_dev, st.st_ino) != expected_id:
                    raise CorruptStoreError(
                        f"existing blob content differs from expected digest {digest}"
                    )
            for _attempt in range(8):
                candidate = f".tmp-{secrets.token_hex(8)}"
                try:
                    fd = os.open(
                        candidate,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                        0o600,
                        dir_fd=sub_fd,
                    )
                    tmp_name = candidate
                    created_tmp = candidate
                    st_tmp = os.fstat(fd)
                    self._owned_temps[(digest[:2], tmp_name)] = (st_tmp.st_dev, st_tmp.st_ino)
                    self._active_temps.add((digest[:2], tmp_name))
                    break
                except FileExistsError:
                    continue
            if tmp_name is None:
                raise CorruptStoreError("could not create blob temp file")
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            verify_fd = os.open(
                tmp_name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=sub_fd,
            )
            with os.fdopen(verify_fd, "rb") as handle:
                written = handle.read()
            if hashlib.sha256(written).hexdigest() != digest:
                raise CorruptStoreError("blob digest verification failed during write")
            os.replace(tmp_name, digest, src_dir_fd=sub_fd, dst_dir_fd=sub_fd)
            tmp_name = None
            os.fsync(sub_fd)
            st_pub = os.stat(digest, dir_fd=sub_fd, follow_symlinks=False)
            return True, (st_pub.st_dev, st_pub.st_ino)
        except BaseException:
            if tmp_name is not None:
                self._active_temps.discard((digest[:2], tmp_name))
                with suppress(OSError):
                    self._unlink_verified_temp(sub_fd, digest[:2], tmp_name)
            raise
        finally:
            if created_tmp is not None:
                self._active_temps.discard((digest[:2], created_tmp))
                self._owned_temps.pop((digest[:2], created_tmp), None)
            os.close(sub_fd)

    def put_blob(self, data: bytes, *, ref_id: str, relpath: str, expires_at: float) -> str:
        digest = hashlib.sha256(data).hexdigest()
        self.ensure_schema()
        # B06: all blob I/O is dirfd-relative inside the verified subdir.
        # C04: file publication and the association transaction are ordered
        # under the database write lock, so purge can never unlink bytes that
        # a concurrently committing association will reference: either purge
        # sees the association, or this call repairs the file afterwards.
        with self._connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                ownership_row = conn.execute(
                    "SELECT st_dev, st_ino FROM blob_ownership WHERE digest=? LIMIT 1",
                    (digest,),
                ).fetchone()
                expected_id = (
                    (int(ownership_row[0]), int(ownership_row[1]))
                    if ownership_row is not None
                    and ownership_row[0] is not None
                    and ownership_row[1] is not None
                    else None
                )
                created_by_terse, created_id = self._ensure_blob_bytes(
                    digest, data, expected_id=expected_id
                )
                if created_by_terse and created_id is not None:
                    conn.execute(
                        "INSERT INTO blob_ownership(digest, created_at, st_dev, st_ino)"
                        " VALUES(?,?,?,?)"
                        " ON CONFLICT(digest) DO UPDATE SET"
                        " created_at=excluded.created_at,"
                        " st_dev=excluded.st_dev,"
                        " st_ino=excluded.st_ino",
                        (digest, time.time(), created_id[0], created_id[1]),
                    )
                # The legacy per-digest row keeps the maximum expiry for
                # reporting only; authoritative ownership is the association
                # row below, renewed solely for THIS (digest, ref_id) (B05).
                conn.execute(
                    "INSERT INTO blobs(digest, ref_id, relpath, size, created_at,"
                    " expires_at) VALUES(?,?,?,?,?,?)"
                    " ON CONFLICT(digest) DO UPDATE SET"
                    " expires_at=MAX(blobs.expires_at, excluded.expires_at)",
                    (digest, ref_id, relpath, len(data), time.time(), expires_at),
                )
                conn.execute(
                    "INSERT INTO blob_refs(digest, ref_id, relpath, expires_at) VALUES(?,?,?,?)"
                    " ON CONFLICT(digest, ref_id) DO UPDATE SET"
                    " relpath=excluded.relpath, expires_at=excluded.expires_at",
                    (digest, ref_id, relpath, expires_at),
                )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return digest

    def _read_blob_file(self, sub_fd: int, digest: str) -> bytes | None:
        try:
            fd = os.open(
                digest,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                dir_fd=sub_fd,
            )
        except OSError:
            return None
        with os.fdopen(fd, "rb") as handle:
            data = handle.read()
        return data if hashlib.sha256(data).hexdigest() == digest else None

    def _open_legacy_blob_subdir(self, digest: str) -> int | None:
        """Read-only view of the pre-namespace shared blob layout, if any."""
        if not self._custom_db:
            return None
        anchor, parts = self._anchor_parts()
        try:
            return self._open_contained_dir(anchor, parts + ["blobs", digest[:2]], create=False)
        except OSError:
            return None

    def get_blob(self, digest: str) -> bytes | None:
        try:
            self.blob_path(digest)  # digest format validation
        except ValueError:
            return None
        try:
            sub_fd = self._open_blob_subdir(digest, create=False)
        except OSError:
            sub_fd = None
        if sub_fd is not None:
            try:
                data = self._read_blob_file(sub_fd, digest)
            finally:
                os.close(sub_fd)
            if data is not None:
                return data
        # Legacy custom layouts kept blobs in the shared parent directory.
        # Reading is safe (the digest is verified); cleanup never touches it.
        legacy_fd = self._open_legacy_blob_subdir(digest)
        if legacy_fd is None:
            return None
        try:
            return self._read_blob_file(legacy_fd, digest)
        finally:
            os.close(legacy_fd)

    def blob_expires_at(self, digest: str) -> float | None:
        self.ensure_schema()
        with self._connect() as conn:
            row = conn.execute("SELECT expires_at FROM blobs WHERE digest=?", (digest,)).fetchone()
        return float(row[0]) if row else None

    def list_blobs(self) -> list[tuple[str, float]]:
        self.ensure_schema()
        with self._connect() as conn:
            rows = conn.execute("SELECT digest, expires_at FROM blobs").fetchall()
        return [(r["digest"], float(r["expires_at"])) for r in rows]

    # Checkpoints
    def save_checkpoint(self, checkpoint: Checkpoint) -> int:
        self.ensure_schema()
        with self._connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                cursor = conn.execute(
                    "INSERT INTO checkpoints(task_id, objective, constraints_json,"
                    " decisions_json, changed_refs_json, pending_json, failures_json,"
                    " next_step, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        checkpoint.task_id,
                        checkpoint.objective,
                        json.dumps(list(checkpoint.constraints)),
                        json.dumps(list(checkpoint.decisions)),
                        json.dumps([list(pair) for pair in checkpoint.changed_refs]),
                        json.dumps(list(checkpoint.pending)),
                        json.dumps(list(checkpoint.failures)),
                        checkpoint.next_step,
                        checkpoint.created_at,
                    ),
                )
                assert cursor.lastrowid is not None
                seq = int(cursor.lastrowid)
                conn.execute(
                    "UPDATE checkpoints SET superseded_by=? WHERE task_id=?"
                    " AND seq<? AND superseded_by IS NULL",
                    (seq, checkpoint.task_id, seq),
                )
                conn.commit()
                return seq
            except BaseException:
                conn.rollback()
                raise

    def _row_checkpoint(self, row: sqlite3.Row) -> Checkpoint:
        return Checkpoint(
            task_id=row["task_id"],
            seq=int(row["seq"]),
            objective=row["objective"],
            constraints=tuple(json.loads(row["constraints_json"])),
            decisions=tuple(json.loads(row["decisions_json"])),
            changed_refs=tuple((str(a), str(b)) for a, b in json.loads(row["changed_refs_json"])),
            pending=tuple(json.loads(row["pending_json"])),
            failures=tuple(json.loads(row["failures_json"])),
            next_step=row["next_step"],
            created_at=float(row["created_at"]),
            superseded_by=int(row["superseded_by"]) if row["superseded_by"] is not None else None,
        )

    def latest_checkpoint(self, task_id: str | None) -> Checkpoint | None:
        self.ensure_schema()
        with self._connect() as conn:
            if task_id is None:
                row = conn.execute(
                    "SELECT * FROM checkpoints WHERE superseded_by IS NULL"
                    " ORDER BY seq DESC LIMIT 1"
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM checkpoints WHERE task_id=? AND superseded_by IS NULL"
                    " ORDER BY seq DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
        return self._row_checkpoint(row) if row else None

    # Retention / usage / capabilities
    def pending_blob_deletions(self) -> list[str]:
        """Digests whose bytes are queued for reclamation, oldest first."""
        self.ensure_schema()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT digest FROM pending_blob_deletions ORDER BY queued_at, digest"
            ).fetchall()
        return [str(row["digest"]) for row in rows]

    def _blobs_dir_fd(self, *, create: bool) -> int:
        return self._open_blob_root(create=create)

    def _scan_orphan_blobs(self, conn: sqlite3.Connection, *, limit: int) -> list[str]:
        """Managed blob files with no association row, bounded by `limit`.

        Runs while the caller holds the database write lock, so no concurrent
        `put_blob` can have published a file without its association yet.
        Symlinks and non-regular names are never candidates (B06).
        """
        if limit <= 0:
            return []
        try:
            blobs_fd = self._blobs_dir_fd(create=False)
        except OSError:
            return []
        found: list[str] = []
        try:
            for prefix in sorted(os.listdir(blobs_fd)):
                if len(found) >= limit:
                    break
                if len(prefix) != 2 or any(c not in "0123456789abcdef" for c in prefix):
                    continue
                try:
                    sub_fd = os.open(prefix, self._DIR_FLAGS, dir_fd=blobs_fd)
                except OSError:
                    continue  # symlinked/tampered shard: never descended
                try:
                    for name in sorted(os.listdir(sub_fd)):
                        if len(found) >= limit:
                            break
                        if (
                            len(name) != 64
                            or not name.startswith(prefix)
                            or any(c not in "0123456789abcdef" for c in name)
                        ):
                            continue
                        try:
                            st = os.stat(name, dir_fd=sub_fd, follow_symlinks=False)
                        except OSError:
                            continue
                        if not stat_module.S_ISREG(st.st_mode):
                            continue
                        referenced = (
                            conn.execute(
                                "SELECT 1 FROM blob_refs WHERE digest=? LIMIT 1", (name,)
                            ).fetchone()
                            or conn.execute(
                                "SELECT 1 FROM blobs WHERE digest=? LIMIT 1", (name,)
                            ).fetchone()
                        )
                        if referenced is not None:
                            continue
                        pending_row = conn.execute(
                            "SELECT 1 FROM pending_blob_deletions WHERE digest=? LIMIT 1", (name,)
                        ).fetchone()
                        owned_row = conn.execute(
                            "SELECT 1 FROM blob_ownership WHERE digest=? LIMIT 1", (name,)
                        ).fetchone()
                        if pending_row is None and owned_row is None:
                            continue
                        # Shared layout: a sibling database may own the
                        # same bytes. Never queue an unproven shard.
                        if self._blob_shared_state(name) != "free":
                            continue
                        if not self._file_matches_digest(sub_fd, name, name):
                            continue
                        found.append(name)
                finally:
                    os.close(sub_fd)
        finally:
            os.close(blobs_fd)
        return found

    def purge_expired(
        self,
        *,
        now: float,
        checkpoint_cutoff: float,
        max_reconcile: int = 256,
        max_usage_events: int = 10_000,
    ) -> dict[str, int]:
        """Expire associations, checkpoints, and usage events, then reclaim bytes.

        The retention transaction is durable before any unlink. Digests whose
        bytes could not be reclaimed stay in `pending_blob_deletions`, so an
        interrupted or failed cleanup is discovered again by the next purge.
        A bounded directory reconciliation also finds blob files left by an
        interrupted publication. Counts distinguish reclaimed bytes (`blobs`)
        from cleanup still pending (`pending_blobs`).
        """
        self.ensure_schema()
        counts = {"blobs": 0, "pending_blobs": 0, "checkpoints": 0, "usage_events": 0}
        with self._connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                # Expire associations individually; shared bytes are
                # removed only when no valid association remains.
                conn.execute("DELETE FROM blob_refs WHERE expires_at<=?", (now,))
                rows = conn.execute(
                    "SELECT digest FROM blobs WHERE digest NOT IN (SELECT digest FROM blob_refs)"
                ).fetchall()
                queued_at = time.time()
                for row in rows:
                    digest = str(row["digest"])
                    owned_by_terse = conn.execute(
                        "SELECT 1 FROM blob_ownership WHERE digest=? LIMIT 1", (digest,)
                    ).fetchone()
                    if owned_by_terse is None:
                        continue
                    # A shared shard another database can still own is never
                    # queued for deletion; ambiguity keeps it too.
                    if self._blob_shared_state(digest) != "free":
                        continue
                    conn.execute(
                        "INSERT OR IGNORE INTO pending_blob_deletions(digest, queued_at)"
                        " VALUES(?,?)",
                        (digest, queued_at),
                    )
                conn.execute("DELETE FROM blobs WHERE digest NOT IN (SELECT digest FROM blob_refs)")
                # Discover managed files with no association at all (crash
                # between file publication and association commit).
                for digest in self._scan_orphan_blobs(conn, limit=max_reconcile):
                    conn.execute(
                        "INSERT OR IGNORE INTO pending_blob_deletions(digest, queued_at)"
                        " VALUES(?,?)",
                        (digest, queued_at),
                    )
                cur = conn.execute(
                    "DELETE FROM checkpoints WHERE created_at<?", (checkpoint_cutoff,)
                )
                counts["checkpoints"] = int(cur.rowcount)
                cur_u = conn.execute(
                    "DELETE FROM usage_events WHERE recorded_at<?", (checkpoint_cutoff,)
                )
                pruned_usage = max(0, int(cur_u.rowcount))
                if max_usage_events >= 0:
                    cur_cap = conn.execute(
                        "DELETE FROM usage_events WHERE id NOT IN ("
                        "SELECT id FROM usage_events ORDER BY id DESC LIMIT ?)",
                        (max_usage_events,),
                    )
                    pruned_usage += max(0, int(cur_cap.rowcount))
                counts["usage_events"] = pruned_usage
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        # Bytes are unlinked only after the retention transaction is durable,
        # and each unlink re-checks under the write lock that no association
        # (including one committed concurrently) references the digest.
        for digest in self.pending_blob_deletions():
            if self._unlink_orphan_blob(digest) == "reclaimed":
                counts["blobs"] += 1
        counts["pending_blobs"] = len(self.pending_blob_deletions())
        return counts

    def _unlink_orphan_blob(self, digest: str) -> str:
        """Resolve one queued deletion under the DB write lock.

        Returns "reclaimed" when the bytes are unlinked or already absent,
        "resolved" when the digest became legitimately referenced again, and
        "pending" when unsafe or failed cleanup must stay visible to a later
        purge.
        """
        try:
            self.blob_path(digest)  # validate format before any unlink
            sub_fd = self._open_blob_subdir(digest, create=False)
        except FileNotFoundError:
            self._clear_pending_blob(digest)  # bytes already gone
            return "reclaimed"
        except (OSError, ValueError):
            return "pending"  # tampered path: never unlink, keep it visible
        try:
            with self._connect() as conn:
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    referenced = (
                        conn.execute(
                            "SELECT 1 FROM blob_refs WHERE digest=? LIMIT 1", (digest,)
                        ).fetchone()
                        or conn.execute(
                            "SELECT 1 FROM blobs WHERE digest=? LIMIT 1", (digest,)
                        ).fetchone()
                    )
                    if referenced is not None:
                        # A concurrent retain made the bytes valid again.
                        conn.execute("DELETE FROM pending_blob_deletions WHERE digest=?", (digest,))
                        conn.commit()
                        return "resolved"
                    if self._blob_shared_state(digest) != "free":
                        # Another database may own the same shared bytes, or
                        # ownership is ambiguous: keep them queued and visible.
                        conn.rollback()
                        return "pending"
                    try:
                        st = os.stat(digest, dir_fd=sub_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        st = None
                    # Unlink regular files dirfd-relatively only; a planted
                    # symlink is left in place, never followed.
                    if st is not None:
                        owned = self._owned_blob_identities(conn)
                        if not self._is_owned_blob_file(sub_fd, digest, st, owned):
                            conn.rollback()
                            return "pending"
                        os.unlink(digest, dir_fd=sub_fd)
                    conn.execute("DELETE FROM pending_blob_deletions WHERE digest=?", (digest,))
                    conn.commit()
                    return "reclaimed"
                except BaseException:
                    conn.rollback()
                    raise
        except OSError:
            # Reclamation failure stays queued for the next purge.
            return "pending"
        finally:
            os.close(sub_fd)

    def _clear_pending_blob(self, digest: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM pending_blob_deletions WHERE digest=?", (digest,))
            conn.commit()

    def record_usage(self, payload: dict[str, object]) -> None:
        self.ensure_schema()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO usage_events(payload_json, recorded_at) VALUES(?,?)",
                (json.dumps(payload, sort_keys=True), time.time()),
            )
            conn.commit()

    def list_usage_events(self, *, kind: str | None = None) -> list[dict[str, object]]:
        """Recorded payloads, optionally filtered by their `kind` field."""
        self.ensure_schema()
        with self._connect() as conn:
            rows = conn.execute("SELECT payload_json FROM usage_events ORDER BY id").fetchall()
        events: list[dict[str, object]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(payload, dict):
                continue
            if kind is None or payload.get("kind") == kind:
                events.append(payload)
        return events

    def upsert_capability(
        self, *, harness: str, version: str, surface: str, operation: str, state: str, evidence: str
    ) -> None:
        self.ensure_schema()
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO capabilities(harness, version, surface, operation,"
                " state, evidence) VALUES(?,?,?,?,?,?)",
                (harness, version, surface, operation, state, evidence),
            )
            conn.commit()

    def list_capabilities(self) -> list[dict[str, str]]:
        self.ensure_schema()
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM capabilities ORDER BY harness, operation").fetchall()
        return [dict(row) for row in rows]

    def clear_all(self) -> None:
        """Remove only state this store provably owns.

        A parent path never establishes ownership. The default store removes
        its own database, its SQLite sidecars and the shared blob shards that
        its own association rows prove it owns; other databases, private
        namespaces, unrelated files and ambiguous legacy shards stay. A custom
        database removes only its database files and its exclusive namespace.
        Symlinked or unverifiable targets are refused before mutation.
        """
        self._fts_ok = None  # the FTS tables are gone with the database
        if self._custom_db:
            self._clear_custom_state()
            return
        self._clear_default_state()

    def _clear_custom_state(self) -> None:
        anchor, parts = self._anchor_parts()
        try:
            state_fd = self._open_contained_dir(anchor, parts, create=False)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise CorruptStoreError(f"symlinked state path refused: {exc}") from exc
        try:
            self._verify_db_files(state_fd)
            owned = self._read_custom_owned_digests(state_fd)
            self._clear_owned_blob_root(owned)
            for suffix in ("-wal", "-shm", "-journal", ""):
                name = self.db_path.name + suffix
                try:
                    st = os.stat(name, dir_fd=state_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise CorruptStoreError(f"unverifiable state file {name}: {exc}") from exc
                if stat_module.S_ISLNK(st.st_mode):
                    raise CorruptStoreError(f"symlinked state file refused: {name}")
                if stat_module.S_ISREG(st.st_mode):
                    os.unlink(name, dir_fd=state_fd)
        finally:
            os.close(state_fd)

    def _read_custom_owned_digests(self, state_fd: int) -> dict[str, tuple[int, int]]:
        """Return blob identities proven owned by this custom database."""
        try:
            st = os.stat(self.db_path.name, dir_fd=state_fd, follow_symlinks=False)
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise CorruptStoreError(f"unverifiable state database: {exc}") from exc
        if not stat_module.S_ISREG(st.st_mode):
            return {}
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                return self._owned_blob_identities(conn)
            finally:
                conn.rollback()

    def _clear_default_state(self) -> None:
        anchor = self.root
        name = self.state_dir.name
        try:
            parent_fd = os.open(anchor, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except OSError as exc:
            raise CorruptStoreError(f"unverifiable workspace root: {exc}") from exc
        try:
            try:
                state_fd = os.open(name, self._DIR_FLAGS, dir_fd=parent_fd)
            except FileNotFoundError:
                return
            except OSError as exc:
                raise CorruptStoreError(
                    f"symlinked state directory refused: {self.state_dir}"
                ) from exc
            try:
                self._verify_db_files(state_fd)
                self._purge_default_contents(state_fd)
            finally:
                os.close(state_fd)
            # Remove the state directory only when nothing foreign remains.
            with suppress(OSError):
                os.rmdir(name, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)

    def _purge_default_contents(self, state_fd: int) -> None:
        """Delete the default database and only the bytes it proves it owns."""
        try:
            st = os.stat(self.db_path.name, dir_fd=state_fd, follow_symlinks=False)
        except FileNotFoundError:
            st = None
        except OSError as exc:
            raise CorruptStoreError(f"unverifiable state database: {exc}") from exc
        if st is not None and stat_module.S_ISREG(st.st_mode):
            # Hold the database write lock while ownership is read and bytes
            # are unlinked, so a concurrent association cannot be missed.
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    owned = self._owned_blob_identities(conn)
                    claims, ambiguous = self._sibling_database_claims(state_fd)
                    self._reclaim_shared_blobs(state_fd, owned, None if ambiguous else claims)
                finally:
                    conn.rollback()
        # Without a readable database there is no ownership record: shared
        # bytes stay untouched. Only the default's own SQLite files go.
        for suffix in ("-wal", "-shm", "-journal", ""):
            name = self.db_path.name + suffix
            try:
                st = os.stat(name, dir_fd=state_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise CorruptStoreError(f"unverifiable state file {name}: {exc}") from exc
            if stat_module.S_ISLNK(st.st_mode):
                raise CorruptStoreError(f"symlinked state file refused: {name}")
            if stat_module.S_ISREG(st.st_mode):
                os.unlink(name, dir_fd=state_fd)

    @staticmethod
    def _owned_blob_identities(conn: sqlite3.Connection) -> dict[str, tuple[int, int]]:
        """Blob identities (st_dev, st_ino) this database provably owns."""
        tables = {
            str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "blob_ownership" not in tables:
            return {}
        cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(blob_ownership)")}
        if "st_dev" not in cols or "st_ino" not in cols:
            return {}
        rows = conn.execute(
            "SELECT digest, st_dev, st_ino FROM blob_ownership"
            " WHERE st_dev IS NOT NULL AND st_ino IS NOT NULL"
        ).fetchall()
        return {str(row[0]): (int(row[1]), int(row[2])) for row in rows}

    def _is_owned_blob_file(
        self,
        sub_fd: int,
        name: str,
        fst: os.stat_result,
        owned: dict[str, tuple[int, int]],
    ) -> bool:
        """Return True only if `name` is a regular file matching its recorded identity and hash."""
        if not stat_module.S_ISREG(fst.st_mode):
            return False
        expected_id = owned.get(name)
        if expected_id is None:
            return False
        if (fst.st_dev, fst.st_ino) != expected_id:
            return False
        return self._file_matches_digest(sub_fd, name, name)

    def _sibling_database_claims(self, state_fd: int) -> tuple[set[str], bool]:
        """Digests claimed by other databases under the state directory.

        Returns (claims, ambiguous). `ambiguous` is true when a database-like
        entry could not be inspected, in which case no shared shard may be
        deleted. Symlinks are never followed.
        """
        claims: set[str] = set()
        ambiguous = False

        def walk(dir_fd: int, prefix: tuple[str, ...]) -> None:
            nonlocal ambiguous, claims
            try:
                names = sorted(os.listdir(dir_fd))
            except OSError:
                ambiguous = True
                return
            for name in names:
                if name == "blobs" or name == self.db_path.name:
                    continue
                if name.startswith(self.db_path.name + "-"):
                    continue
                try:
                    st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                except OSError:
                    ambiguous = True
                    continue
                if stat_module.S_ISDIR(st.st_mode):
                    try:
                        child = os.open(name, self._DIR_FLAGS, dir_fd=dir_fd)
                    except OSError:
                        ambiguous = True
                        continue
                    try:
                        walk(child, prefix + (name,))
                    finally:
                        os.close(child)
                elif name.endswith(".db"):
                    if not stat_module.S_ISREG(st.st_mode):
                        ambiguous = True
                        continue
                    digests = self._database_digests(self.db_path.parent.joinpath(*prefix, name))
                    if digests is None:
                        ambiguous = True
                    else:
                        claims |= digests

        walk(state_fd, ())
        return claims, ambiguous

    @staticmethod
    def _database_digests(path: Path) -> set[str] | None:
        """Read-only digest claims of one sibling database; None if unclear."""
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.5)
        except sqlite3.Error:
            return None
        try:
            tables = {
                str(row[0])
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            found: set[str] = set()
            for table in ("blobs", "blob_refs", "pending_blob_deletions"):
                if table in tables:
                    found.update(str(row[0]) for row in conn.execute(f"SELECT digest FROM {table}"))
            return found
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    def _blob_shared_state(self, digest: str) -> str:
        """ "free", "claimed" or "ambiguous" for a shared-layout digest.

        Custom databases own an exclusive namespace, so every digest is free.
        """
        if self._custom_db:
            return "free"
        try:
            state_fd = self._state_dir_fd(create=False)
        except FileNotFoundError:
            return "free"
        except OSError:
            return "ambiguous"
        try:
            claims, ambiguous = self._sibling_database_claims(state_fd)
        finally:
            os.close(state_fd)
        if ambiguous:
            return "ambiguous"
        return "claimed" if digest in claims else "free"

    def _reclaim_shared_blobs(
        self, state_fd: int, owned: dict[str, tuple[int, int]], claims: set[str] | None
    ) -> None:
        """Unlink shared shards proven owned and not claimed by a sibling."""
        try:
            blobs_fd = os.open("blobs", self._DIR_FLAGS, dir_fd=state_fd)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise CorruptStoreError(f"symlinked blob root refused: {exc}") from exc
        try:
            self._reclaim_blobs_in_dir(blobs_fd, owned, claims)
        finally:
            os.close(blobs_fd)
        if claims is not None and not any(
            name != self.db_path.name and name.endswith(".db") for name in os.listdir(state_fd)
        ):
            with suppress(OSError):
                os.rmdir("blobs", dir_fd=state_fd)

    def _file_matches_digest(self, sub_fd: int, name: str, digest: str) -> bool:
        """Return True only if `name` in `sub_fd` is a regular file hashing to `digest`."""
        try:
            fd = os.open(
                name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=sub_fd,
            )
        except OSError:
            return False
        hasher = hashlib.sha256()
        try:
            with os.fdopen(fd, "rb") as handle:
                while chunk := handle.read(65536):
                    hasher.update(chunk)
        except OSError:
            return False
        return hasher.hexdigest() == digest

    def _reclaim_blobs_in_dir(
        self, blobs_fd: int, owned: dict[str, tuple[int, int]], claims: set[str] | None
    ) -> None:
        """Unlink shards in blobs_fd proven owned and not claimed by a sibling.

        `claims` is None when sibling ownership is ambiguous: nothing is
        deleted in that case, because a parent path never proves ownership.
        """
        if not owned or claims is None:
            return
        for prefix in sorted(os.listdir(blobs_fd)):
            if len(prefix) != 2 or any(c not in "0123456789abcdef" for c in prefix):
                continue
            try:
                st = os.stat(prefix, dir_fd=blobs_fd, follow_symlinks=False)
            except OSError:
                continue
            if stat_module.S_ISLNK(st.st_mode):
                raise CorruptStoreError(f"symlinked blob shard refused: {prefix}")
            if not stat_module.S_ISDIR(st.st_mode):
                continue
            try:
                sub_fd = os.open(prefix, self._DIR_FLAGS, dir_fd=blobs_fd)
            except OSError as exc:
                raise CorruptStoreError(f"symlinked blob shard refused: {prefix}") from exc
            try:
                for name in sorted(os.listdir(sub_fd)):
                    self._reclaim_blob_entry(sub_fd, prefix, name, owned, claims)
            finally:
                os.close(sub_fd)
            with suppress(OSError):
                os.rmdir(prefix, dir_fd=blobs_fd)

    def _reclaim_blob_entry(
        self,
        sub_fd: int,
        prefix: str,
        name: str,
        owned: dict[str, tuple[int, int]],
        claims: set[str],
    ) -> None:
        if name.startswith(".tmp-"):
            self._unlink_verified_temp(sub_fd, prefix, name)
            return
        is_owned_blob = (
            len(name) == 64 and name.startswith(prefix) and name in owned and name not in claims
        )
        if not is_owned_blob:
            return
        try:
            fst = os.stat(name, dir_fd=sub_fd, follow_symlinks=False)
        except OSError:
            return
        if not self._is_owned_blob_file(sub_fd, name, fst, owned):
            return
        os.unlink(name, dir_fd=sub_fd)

    def _clear_owned_blob_root(self, owned: dict[str, tuple[int, int]]) -> None:
        """Remove only blobs this database provably owns; preserve all else."""
        anchor, parts = self._blob_root_parts()
        try:
            parent_fd = self._open_contained_dir(anchor, parts[:-1], create=False)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise CorruptStoreError(f"symlinked blob container refused: {exc}") from exc
        try:
            try:
                fd = os.open(parts[-1], self._DIR_FLAGS, dir_fd=parent_fd)
            except FileNotFoundError:
                fd = -1
            except OSError as exc:
                raise CorruptStoreError(f"symlinked blob namespace refused: {parts[-1]}") from exc
            if fd >= 0:
                try:
                    self._reclaim_blobs_in_dir(fd, owned, set())
                finally:
                    os.close(fd)
                with suppress(OSError):
                    os.rmdir(parts[-1], dir_fd=parent_fd)
        finally:
            os.close(parent_fd)
        if len(parts) < 2:
            return
        try:
            anchor_fd = os.open(anchor, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except OSError:
            return
        try:
            with suppress(OSError):
                os.rmdir(parts[0], dir_fd=anchor_fd)
        finally:
            os.close(anchor_fd)
