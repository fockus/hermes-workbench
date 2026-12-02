"""Service-side drivers of the hermes-recall checkers: fake embedders (design ``Embedder``), a running
service over its HTTP API, and reads of the store files (never created here) under ``$HERMES_HOME/recall/``."""

from __future__ import annotations

import hashlib
import math
import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from rc_contract_harness import Env, eventually, http, require

WORD = re.compile(r"\w+", re.UNICODE)


class FakeEmbedder:
    """Deterministic bag-of-words vectors; records every text and every unload. ``gate``, when set,
    holds ``embed_documents`` until it is released (a rebuild that is still running)."""

    def __init__(self, model_id: str = "fake/bow-a", dimensions: int = 64, gate: threading.Event | None = None):
        self.model_id, self.dimensions, self.max_tokens = model_id, dimensions, 512
        self.documents: list[str] = []
        self.queries: list[str] = []
        self.unloads = 0
        self.gate = gate

    def _vector(self, text: str) -> list[float]:
        vec = [0.0] * self.dimensions
        for word in WORD.findall(text.lower()):
            vec[int(hashlib.md5(word.encode()).hexdigest(), 16) % self.dimensions] += 1.0
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if self.gate is not None:
            self.gate.wait(30)
        self.documents.extend(texts)
        return [self._vector(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        self.queries.append(text)
        return self._vector(text)

    def unload(self) -> None:
        self.unloads += 1


class Service:
    def __init__(self, server: Any, req: str, home: Path):
        self.server, self.req, self.home = server, req, home
        self.host, self.port = server.server_address[:2]
        self.url = "http://127.0.0.1:%d" % self.port

    def call(self, method: str, path: str, body: Any = None, timeout: float = 10.0) -> tuple[int, Any]:
        return http(method, self.url + path, body, timeout)

    def ready(self, timeout: float = 10.0) -> bool:
        return bool(eventually(lambda: self.call("GET", "/v1/status")[0] == 200, timeout))

    def status(self) -> dict:
        code, body = self.call("GET", "/v1/status")
        require(self.req, code == 200 and isinstance(body, dict), "GET /v1/status answered %r %r" % (code, body))
        return body

    def search(self, query: str, kind: str = "general", project_id: str | None = None, *,
               all_scopes: bool = False, k: int = 10, profile: str = "default") -> dict:
        body = {"profile": profile, "scope": {"kind": kind, "project_id": project_id}, "query": query,
                "k": k, "all_scopes": all_scopes}
        code, out = self.call("POST", "/v1/search", body)
        require(self.req, code == 200 and isinstance(out, dict) and isinstance(out.get("hits"), list),
                "POST /v1/search answered %r %r" % (code, out))
        return out

    def hits(self, *args: Any, **kw: Any) -> list[dict]:
        return self.search(*args, **kw)["hits"]

    def find(self, query: str, needle: str, *args: Any, timeout: float = 8.0, **kw: Any) -> dict | None:
        """The first hit whose fragment or ref contains ``needle``, polled until ``timeout``."""
        def look():
            return next((h for h in self.hits(query, *args, **kw)
                         if needle in str(h.get("fragment", "")) + str(h.get("ref", ""))), None)
        return eventually(look, timeout)

    def post(self, path: str, body: dict) -> tuple[int, Any]:
        return self.call("POST", path, body)


@contextmanager
def running(product: Any, env: Env, embedder: Any = None, reranker: Any = None,
            wait: bool = True) -> Iterator[Service]:
    """The service over ``env.hermes_home``, serving on 127.0.0.1 until the block ends."""
    embedder = embedder if embedder is not None else FakeEmbedder()
    server = product.create_server(env.hermes_home, embedder=embedder, reranker=reranker)
    env.ports.add(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    svc = Service(server, product.req, env.hermes_home)
    try:
        if wait:
            require(product.req, svc.ready(), "the service never answered GET /v1/status with 200")
        yield svc
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def store(env: Env, name: str = "default") -> Path:
    return env.hermes_home / "recall" / ("%s.sqlite" % name)


def query(env: Env, sql: str, args: tuple = (), name: str = "default") -> list[tuple]:
    path = store(env, name)
    if not path.exists():
        return []
    conn = sqlite3.connect("file:%s?mode=rw" % path, uri=True, timeout=10)  # rw: a WAL file may lack -shm
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def dump(env: Env, name: str = "default", skip: str = "chunks") -> str:
    """Every text cell of the store except table ``skip`` (where decisions such as caps are recorded)."""
    out = []
    for (table,) in query(env, "SELECT name FROM sqlite_master WHERE type='table'", name=name):
        if table == skip or table.startswith(skip) or "fts" in table.lower():
            continue
        for row in query(env, 'SELECT * FROM "%s"' % table, name=name):
            out.extend(str(cell) for cell in row if isinstance(cell, str))
    return "\n".join(out)
