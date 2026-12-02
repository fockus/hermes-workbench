"""Search test corpus for hermes-recall: real indexes in a temporary HERMES_HOME, filled through
``Index.put_source`` + ``chunk_document``, and a deterministic fake embedder standing for the ONNX model.
``hermes_recall`` is imported lazily: ``recall/`` joins sys.path only inside a test (conftest)."""

from __future__ import annotations

import dataclasses
import re
import zlib

MODEL = "fake/search@1"
DIMS = 16


class FakeEmbedder:
    """Bag-of-words vectors hashed into ``DIMS`` dimensions; a text containing a word of ``fixed``
    gets that word's vector instead (the first match in ``fixed`` order wins)."""

    def __init__(self, fixed: dict[str, tuple[float, ...]] | None = None, model_id: str = MODEL):
        self.model_id = model_id
        self.dimensions = DIMS
        self.max_tokens = 512
        self.fixed = fixed or {}
        self.queries: list[str] = []

    def _vector(self, text: str) -> list[float]:
        low = text.lower()
        for word, vec in self.fixed.items():
            if word in low:
                return list(vec) + [0.0] * (DIMS - len(vec))
        out = [0.0] * DIMS
        for word in re.findall(r"\w+", low):
            out[zlib.crc32(word.encode()) % DIMS] += 1.0
        return out

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        self.queries.append(text)
        return self._vector(text)

    def unload(self) -> None:
        pass


class World:
    """Opened indexes by name (``default`` profile and ``shared-wiki``); callable as ``indexes(name)``."""

    def __init__(self, home):
        self.home = home
        self._open: dict = {}

    def __call__(self, name: str):
        if name not in self._open:
            from hermes_recall.store import open_index

            self._open[name] = open_index(self.home, name)
        return self._open[name]

    def doc(self, name: str, ref: str, text: str, *, kind: str = "bank", scope: str = "general",
            project_id: str | None = None) -> list[int]:
        """Index one document and return its chunk ids."""
        from hermes_recall.chunker import chunk_document
        from hermes_recall.store import Source

        chunks = chunk_document(text, source=kind, ref=ref, date="2026-11-23", scope=scope).chunks
        source = Source(kind=kind, ref=ref, scope=scope, project_id=project_id, machine="test", hash=ref, mtime=0.0)
        return self(name).put_source(source, chunks).result()

    def embed(self, name: str, embedder: FakeEmbedder, skip: tuple[int, ...] = ()) -> None:
        """Store vectors for every chunk of ``name`` except ``skip`` and record the model id."""
        idx = self(name)
        todo = [(cid, text) for cid, text in idx.missing_vectors(embedder.model_id, limit=10_000) if cid not in skip]
        idx.set_vectors(embedder.model_id, zip([c for c, _ in todo], embedder.embed_documents([t for _, t in todo])))
        idx.set_model_id(embedder.model_id).result()

    def close(self) -> None:
        for idx in self._open.values():
            idx.close()


class Vanishing:
    """An index whose ``chunks`` misses ``gone`` and moves ``rescope`` ids to another scope, as when the
    indexer replaces a source mid-search."""

    def __init__(self, idx, gone, rescope: dict[int, str] | None = None):
        self._idx, self._gone, self._rescope = idx, set(gone), rescope or {}

    def __getattr__(self, name):
        return getattr(self._idx, name)

    def chunks(self, ids):
        rows = {cid: row for cid, row in self._idx.chunks(ids).items() if cid not in self._gone}
        return {cid: dataclasses.replace(row, scope=self._rescope.get(cid, row.scope)) for cid, row in rows.items()}
