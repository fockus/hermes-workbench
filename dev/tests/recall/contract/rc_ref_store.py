"""Reference store of the contract checkers (never the product): one SQLite file per index with the
tasks.md Task 2 tables, FTS5 over header + text, vectors as float32 blobs; every write under the
index's single lock (its write queue). ``wal=False`` is the REQ-027 violation."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Iterable

import numpy as np

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources(id INTEGER PRIMARY KEY, kind TEXT, ref TEXT, scope TEXT, project_id TEXT,
    machine TEXT, hash TEXT, mtime REAL, updated_at REAL, note TEXT, UNIQUE(kind, ref));
CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, source_id INTEGER, ordinal INTEGER, lines TEXT,
    header TEXT, text TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(body);
CREATE TABLE IF NOT EXISTS vectors(chunk_id INTEGER PRIMARY KEY, model_id TEXT, dim INTEGER, blob BLOB);
CREATE TABLE IF NOT EXISTS index_meta(key TEXT PRIMARY KEY, value TEXT);
"""


class Index:
    def __init__(self, path: Path, wal: bool = True):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
        self.conn.execute("PRAGMA journal_mode=%s" % ("WAL" if wal else "DELETE"))
        self.conn.executescript(SCHEMA)
        self.last_indexed: float | None = None
        self.last_error: str | None = None

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    def rows(self, sql: str, args: Iterable = ()) -> list:
        with self.lock:
            return self.conn.execute(sql, tuple(args)).fetchall()

    def meta(self, key: str) -> str | None:
        found = self.rows("SELECT value FROM index_meta WHERE key = ?", (key,))
        return found[0][0] if found else None

    def set_meta(self, key: str, value: str) -> None:
        with self.lock, self.conn:
            self.conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES (?, ?)", (key, value))

    def source(self, kind: str, ref: str) -> tuple | None:
        found = self.rows("SELECT id, hash, note FROM sources WHERE kind = ? AND ref = ?", (kind, ref))
        return found[0] if found else None

    def put(self, kind: str, ref: str, scope: str, project_id: str | None, machine: str, digest: str,
            mtime: float, chunks: list[tuple], note: str | None, now: float, append: bool = False) -> list[int]:
        """Insert or replace (``append``: extend) a source with ``(lines, header, text)`` chunks."""
        with self.lock, self.conn:
            found = self.source(kind, ref)
            if found and not append:
                self._drop(found[0])
                found = None
            if found:
                sid = found[0]
                self.conn.execute("UPDATE sources SET updated_at = ? WHERE id = ?", (now, sid))
            else:
                sid = self.conn.execute(
                    "INSERT INTO sources(kind, ref, scope, project_id, machine, hash, mtime, updated_at, note) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (kind, ref, scope, project_id, machine, digest, mtime, now, note)).lastrowid
            start = self.conn.execute("SELECT COUNT(*) FROM chunks WHERE source_id = ?", (sid,)).fetchone()[0]
            ids = []
            for n, (lines, header, text) in enumerate(chunks):
                cid = self.conn.execute("INSERT INTO chunks(source_id, ordinal, lines, header, text) VALUES (?,?,?,?,?)",
                                        (sid, start + n, lines, header, text)).lastrowid
                self.conn.execute("INSERT INTO chunks_fts(rowid, body) VALUES (?, ?)", (cid, header + "\n" + text))
                ids.append(cid)
            self.last_indexed = now
            return ids

    def _drop(self, sid: int) -> int:
        ids = [c for (c,) in self.conn.execute("SELECT id FROM chunks WHERE source_id = ?", (sid,))]
        for cid in ids:
            self.conn.execute("DELETE FROM chunks_fts WHERE rowid = ?", (cid,))
            self.conn.execute("DELETE FROM vectors WHERE chunk_id = ?", (cid,))
        self.conn.execute("DELETE FROM chunks WHERE source_id = ?", (sid,))
        self.conn.execute("DELETE FROM sources WHERE id = ?", (sid,))
        return len(ids)

    def delete(self, kinds: Iterable[str], ref: str) -> int:
        with self.lock, self.conn:
            found = self.conn.execute("SELECT id FROM sources WHERE ref = ? AND kind IN (%s)"
                                      % ",".join("?" * len(tuple(kinds))), (ref, *kinds)).fetchall()
            return sum(self._drop(sid) for (sid,) in found)

    def refs(self, kinds: Iterable[str]) -> dict[str, str]:
        kinds = tuple(kinds)
        return dict(self.rows("SELECT ref, hash FROM sources WHERE kind IN (%s)" % ",".join("?" * len(kinds)), kinds))

    def bm25(self, terms: list[str], limit: int = 50) -> list[int]:
        if not terms:
            return []
        expr = " OR ".join('"%s"' % t.replace('"', "") for t in terms)
        return [r for (r,) in self.rows("SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY rank LIMIT ?",
                                        (expr, limit))]

    def chunk_rows(self, ids: Iterable[int]) -> dict[int, tuple]:
        ids = list(ids)
        if not ids:
            return {}
        sql = ("SELECT c.id, s.kind, s.ref, c.lines, s.scope, c.text FROM chunks c JOIN sources s ON s.id = c.source_id "
               "WHERE c.id IN (%s)" % ",".join("?" * len(ids)))
        return {row[0]: row[1:] for row in self.rows(sql, ids)}

    def missing_vectors(self, model_id: str, limit: int = 256) -> list[tuple[int, str]]:
        return self.rows("SELECT c.id, c.header || char(10) || c.text FROM chunks c LEFT JOIN vectors v "
                         "ON v.chunk_id = c.id AND v.model_id = ? WHERE v.chunk_id IS NULL LIMIT ?", (model_id, limit))

    def set_vectors(self, model_id: str, pairs: list[tuple[int, list[float]]]) -> None:
        with self.lock, self.conn:
            for cid, vec in pairs:
                arr = np.asarray(vec, dtype=np.float32)
                self.conn.execute("INSERT OR REPLACE INTO vectors(chunk_id, model_id, dim, blob) VALUES (?,?,?,?)",
                                  (cid, model_id, arr.size, arr.tobytes()))

    def dense(self, model_id: str, query: list[float], limit: int = 50) -> list[int]:
        rows = self.rows("SELECT chunk_id, blob FROM vectors WHERE model_id = ?", (model_id,))
        if not rows:
            return []
        matrix = np.stack([np.frombuffer(b, dtype=np.float32) for _, b in rows])
        q = np.asarray(query, dtype=np.float32)
        scores = matrix @ q / ((np.linalg.norm(matrix, axis=1) * (np.linalg.norm(q) or 1.0)) + 1e-9)
        return [rows[i][0] for i in np.argsort(-scores)[:limit]]

    def counts(self) -> tuple[int, int]:
        return self.rows("SELECT COUNT(*) FROM chunks")[0][0], self.rows("SELECT COUNT(*) FROM sources")[0][0]
