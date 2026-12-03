"""Reference recall engine of the contract checkers (never the product): indexing, reconciliation,
catch-up, hybrid search, rebuild, idle unload and status. ``V`` holds the REQ ids to violate."""

from __future__ import annotations

import hashlib
import queue
import re
import socket
import threading
import time
from concurrent.futures import Future
from pathlib import Path

import rc_ref_sources as src
from rc_ref_store import Index

WORD = re.compile(r"\w{2,}", re.UNICODE)
SESSION_KINDS = ("session", "session_summary", "compaction")
IDLE, STALE = 1800.0, 300.0


def _redact(text: str) -> str:
    from agent.redact import redact_sensitive_text
    return redact_sensitive_text(text, force=True, file_read=True, secret_file=True, redact_url_credentials=True)


class Engine:
    def __init__(self, home: Path, embedder, reranker, V: set):
        self.home, self.embedder, self.reranker, self.V = Path(home), embedder, reranker, V
        self.machine = "" if "REQ-001" in V else socket.gethostname() or "local"
        self.indexes: dict[str, Index] = {}
        self.queues: dict[str, queue.Queue] = {}
        self.lock, self.embed_lock = threading.RLock(), threading.Lock()
        self.ready, self.loaded, self.rebuilding = False, False, False
        self.last_used = time.monotonic()
        self.last_reconcile = 0.0
        self.rebuild = {"state": "idle", "progress": 1.0}
        self.closed = threading.Event()
        threading.Thread(target=self._idle_loop, daemon=True).start()

    # ── plumbing ──
    def profiles(self) -> dict[str, Path]:
        found = {"default": self.home}
        root = self.home / "profiles"
        if root.is_dir():
            found.update({p.name: p for p in sorted(root.iterdir()) if p.is_dir()})
        return found

    def index(self, name: str) -> Index:
        with self.lock:
            if name not in self.indexes:
                self.indexes[name] = Index(self.home / "recall" / ("%s.sqlite" % name), wal="REQ-027" not in self.V)
                self.queues[name] = queue.Queue()
                threading.Thread(target=self._worker, args=(name,), daemon=True).start()
            return self.indexes[name]

    def _worker(self, name: str) -> None:
        q = self.queues[name]
        while True:
            job = q.get()
            if job is None:
                return
            fn, fut = job
            try:
                fut.set_result(fn())
            except Exception as exc:  # noqa: BLE001 - recorded as the index's last error
                self.indexes[name].last_error = repr(exc)
                fut.set_exception(exc)

    def write(self, name: str, fn, wait: bool = False):
        self.index(name)
        fut: Future = Future()
        self.queues[name].put((fn, fut))
        return fut.result(30) if wait else fut

    def close(self) -> None:
        self.closed.set()
        for name, q in list(self.queues.items()):
            q.put(None)
            self.indexes[name].close()

    def _text(self, text: str) -> str:
        return text if "REQ-024" in self.V else _redact(text)

    def _use(self) -> None:
        self.loaded, self.last_used = True, time.monotonic()

    def idle_check(self) -> None:
        if self.loaded and "REQ-019" not in self.V and time.monotonic() - self.last_used >= IDLE:
            self.embedder.unload()
            self.loaded = False

    def _idle_loop(self) -> None:
        while not self.closed.wait(0.5):
            self.idle_check()

    def _embed_new(self, idx: Index) -> None:
        if self.embedder is None or self.rebuilding:
            return
        model = self.embedder.model_id
        if idx.meta("model_id") not in (None, model):
            return
        with self.embed_lock:
            while batch := idx.missing_vectors(model):
                self._use()
                idx.set_vectors(model, list(zip([c for c, _ in batch], self.embedder.embed_documents([t for _, t in batch]))))
            if "REQ-016" not in self.V:
                idx.set_meta("model_id", model)

    def _put(self, name, kind, ref, scope, pid, blocks, ts, digest="", note=None, append=False) -> int:
        idx = self.index(name)
        chunks = [(lines, src.header(kind, ref, ts, scope), body) for lines, body in blocks]
        ids = idx.put(kind, ref, scope, pid, self.machine, digest, ts, chunks, note, time.time(), append)
        self._embed_new(idx)
        return len(ids)

    # ── lifecycle ──
    def start(self) -> None:
        for path in sorted((self.home / "recall").glob("*.sqlite")):
            self.index(path.stem)
        self.reconcile()
        if "REQ-015" not in self.V:
            self.catch_up_sessions()
        stale = [i for i in self.indexes.values() if i.meta("model_id") not in (None, getattr(self.embedder, "model_id", None))]
        if stale and self.embedder is not None:
            self.rebuilding, self.rebuild = True, {"state": "running", "progress": 0.0}
            if "REQ-026" in self.V:
                self._rebuild(stale)
            else:
                threading.Thread(target=self._rebuild, args=(stale,), daemon=True).start()
        self.ready = True

    def _rebuild(self, stale: list[Index]) -> None:
        model = self.embedder.model_id
        for n, idx in enumerate(stale):
            with idx.lock, idx.conn:
                idx.conn.execute("DELETE FROM vectors WHERE model_id != ?", (model,))
            while batch := idx.missing_vectors(model):
                vecs = self.embedder.embed_documents([t for _, t in batch])
                idx.set_vectors(model, list(zip([c for c, _ in batch], vecs)))
            idx.set_meta("model_id", model)
            self.rebuild["progress"] = (n + 1) / len(stale)
        self._use()
        self.rebuilding, self.rebuild = False, {"state": "done", "progress": 1.0}

    def reconcile(self) -> None:
        self.last_reconcile = time.time()
        seen: dict[str, set] = {}
        for name, kind, path, scope, pid in src.file_sources(self.home, self.profiles()):
            raw, ref = path.read_bytes(), str(path)
            seen.setdefault(name, set()).add(ref)
            digest = hashlib.sha256(raw).hexdigest()
            found = self.index(name).source(kind, ref)
            if found and found[1] == digest and "REQ-014" not in self.V:
                continue
            blocks, note = src.file_chunks(raw, cap="REQ-025" not in self.V)
            self._put(name, kind, ref, scope, pid, [(ln, self._text(b)) for ln, b in blocks], path.stat().st_mtime,
                      digest, note)
        if "REQ-023" not in self.V:
            for name, idx in list(self.indexes.items()):
                for ref in idx.refs(("memory_bank", "wiki")):
                    if ref not in seen.get(name, set()):
                        idx.delete(("memory_bank", "wiki"), ref)

    def catch_up_sessions(self) -> None:
        for name, ph in self.profiles().items():
            for sid, pid, turns, summaries in src.sessions(ph):
                idx = self.index(name)
                digest = hashlib.sha256(repr(turns).encode()).hexdigest()
                found = idx.source("session", sid)
                if turns and (found is None or found[1] != digest):
                    self._put(name, "session", sid, src.scope_of(pid), pid, [(None, self._text(t)) for _, t, _ in turns],
                              turns[-1][2], digest)
                digest = hashlib.sha256(repr(summaries).encode()).hexdigest()
                found = idx.source("compaction", sid)
                if summaries and (found is None or found[1] != digest):
                    self._put(name, "compaction", sid, src.scope_of(pid), pid,
                              [(None, self._text(text)) for text, _ in summaries], summaries[-1][1], digest)

    # ── API ──
    def index_turn(self, profile: str, sid: str, pid: str | None, messages: list[dict]) -> int:
        blocks = [(None, self._text(str(m.get("text", "")))) for m in messages
                  if m.get("text") and m.get("role") in ("user", "assistant")]
        ts = float(messages[-1].get("ts") or time.time()) if messages else time.time()
        self.write(profile, lambda: self._put(profile, "session", sid, src.scope_of(pid), pid, blocks, ts, append=True))
        return len(blocks)

    def summary(self, profile: str, kind: str, sid: str, text: str) -> None:
        if kind == "compaction" and "REQ-003" in self.V:
            kind = "session"
        blocks = [(None, self._text(text))]
        self.write(profile, lambda: self._put(profile, kind, sid, "general", None, blocks, time.time(),
                                              append=kind != "session_summary"))

    def delete_session(self, profile: str, sid: str) -> int:
        kinds = ("session", "compaction") if "REQ-022" in self.V else SESSION_KINDS
        return self.write(profile, lambda: self.index(profile).delete(kinds, sid), wait=True)

    def status(self) -> dict:
        indexes = []
        for name, idx in sorted(self.indexes.items()):
            chunks, sources = idx.counts()
            notes = [n for (n,) in idx.rows("SELECT note FROM sources WHERE note IS NOT NULL")]
            indexes.append({"profile": name, "chunks": chunks, "sources": sources, "last_indexed": idx.last_indexed,
                            "last_error": idx.last_error, "notes": notes})
        out = {"model": getattr(self.embedder, "model_id", None), "loaded": self.loaded, "rebuild": dict(self.rebuild),
               "eval": {}}
        if "REQ-029" not in self.V:
            out["indexes"] = indexes
        return out
