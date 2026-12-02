"""RC-FAST: a search never waits behind a background embedding batch (live smoke 2026-11-23, check 3).
While the embedder is held, the query embedding gives up after a short bound and the search answers from
BM25 (``degraded: true``); with the embedder free the dense path is unchanged."""

import threading
import time

from rc_world import write
from test_server import Recorder, call, eventually, search, serve


class Holdable(Recorder):
    """``embed_documents`` blocks while ``hold`` is set (a background batch on CPU, 10 s at most)."""

    def __init__(self):
        super().__init__()
        self.hold, self.entered = threading.Event(), threading.Event()

    def embed_documents(self, texts):
        if self.hold.is_set():
            self.entered.set()
            deadline = time.monotonic() + 10
            while self.hold.is_set() and time.monotonic() < deadline:
                time.sleep(0.02)
        return super().embed_documents(texts)


def test_search_while_a_background_batch_holds_the_embedder_answers_from_bm25_fast(recall_home):
    write(recall_home / ".memory-bank" / "otter.md", "# Otter\nthe otter builds a dam\n")
    embedder = Holdable()
    with serve(recall_home, embedder=embedder) as srv:
        assert eventually(lambda: not search(srv, "otter dam")[1]["degraded"])  # embedded, dense ready
        embedder.hold.set()
        background = threading.Thread(target=srv.engine.embedder.embed_documents, args=(["batch"],), daemon=True)
        background.start()
        try:
            assert embedder.entered.wait(5)
            start = time.perf_counter()
            code, body = search(srv, "otter dam")
            elapsed = time.perf_counter() - start
        finally:
            embedder.hold.clear()
            background.join(12)

    assert code == 200
    assert elapsed < 2.0
    assert body["degraded"] is True
    assert [h for h in body["hits"] if "otter" in h["fragment"]]


class Paired(Holdable):
    """A model that can open a second session, as ``OnnxEmbedder`` does."""

    def twin(self):
        self.second = Recorder()
        return self.second


def test_search_stays_dense_while_a_background_batch_runs_when_the_model_has_a_second_session(recall_home):
    write(recall_home / ".memory-bank" / "otter.md", "# Otter\nthe otter builds a dam\n")
    embedder = Paired()
    with serve(recall_home, embedder=embedder) as srv:
        assert eventually(lambda: not search(srv, "otter dam")[1]["degraded"])
        embedder.hold.set()
        background = threading.Thread(target=srv.engine.embedder.embed_documents, args=(["batch"],), daemon=True)
        background.start()
        try:
            assert embedder.entered.wait(5)
            start = time.perf_counter()
            code, body = search(srv, "otter dam")
            elapsed = time.perf_counter() - start
        finally:
            embedder.hold.clear()
            background.join(12)

    assert (code, body["degraded"]) == (200, False)
    assert elapsed < 1.0
    assert "otter dam" in embedder.second.queries and "otter dam" not in embedder.queries


def test_both_sessions_are_unloaded_when_idle(recall_home):
    from hermes_recall.embedders import QueryEmbedder

    class Session(Recorder):
        loaded = False

        def embed_query(self, text):
            self.loaded = True
            return super().embed_query(text)

        def unload(self):
            self.loaded = False

    class Pair(Session):
        def twin(self):
            self.second = Session()
            return self.second

    now = [0.0]
    inner = Pair()
    wrapped = QueryEmbedder(inner, idle_seconds=10, clock=lambda: now[0])
    wrapped.embed_query_bounded("q")
    assert wrapped.loaded and inner.second.loaded
    now[0] = 11.0
    assert wrapped.check_idle() is True
    assert not wrapped.loaded and not inner.second.loaded


def test_only_the_document_session_is_limited_to_a_few_cores(monkeypatch, tmp_path):
    import onnxruntime
    import tokenizers
    from hermes_recall import embedders

    opened = []
    monkeypatch.setattr(onnxruntime, "InferenceSession", lambda path, providers, sess_options=None:
                        opened.append(sess_options and sess_options.intra_op_num_threads))
    monkeypatch.setattr(tokenizers.Tokenizer, "from_file", lambda path: type("T", (), {
        "no_truncation": lambda s: None, "no_padding": lambda s: None})())
    documents = embedders.OnnxEmbedder(embedders.MODELS["pplx-v1"], tmp_path)
    queries = documents.twin()
    documents._load()
    queries._load()
    assert opened == [embedders.DOCUMENT_THREADS, None]


def test_embed_only_while_the_embedder_is_held_returns_no_vector_fast(recall_home):
    write(recall_home / ".memory-bank" / "otter.md", "# Otter\nthe otter builds a dam\n")
    embedder = Holdable()
    with serve(recall_home, embedder=embedder) as srv:
        assert eventually(lambda: not search(srv, "otter dam")[1]["degraded"])
        embedder.hold.set()
        background = threading.Thread(target=srv.engine.embedder.embed_documents, args=(["batch"],), daemon=True)
        background.start()
        try:
            assert embedder.entered.wait(5)
            start = time.perf_counter()
            code, body = search(srv, "otter dam", k=0, embed_only=True)
            elapsed = time.perf_counter() - start
        finally:
            embedder.hold.clear()
            background.join(12)

    assert (code, body["embedding"], body["degraded"]) == (200, None, True)
    assert elapsed < 2.0


def test_search_with_a_free_embedder_stays_dense_and_embeds_the_query(recall_home):
    write(recall_home / ".memory-bank" / "otter.md", "# Otter\nthe otter builds a dam\n")
    embedder = Holdable()
    with serve(recall_home, embedder=embedder) as srv:
        assert eventually(lambda: not search(srv, "otter dam")[1]["degraded"])
        code, body = search(srv, "otter dam")

        assert code == 200 and body["degraded"] is False
        assert "otter dam" in embedder.queries
        assert call(srv, "POST", "/v1/search", {"profile": "default", "query": "otter", "k": 0,
                                                "embed_only": True})[1]["embedding"]


def test_client_default_search_timeout_is_ten_seconds():
    from plugin.client import Client

    assert Client("http://127.0.0.1:1").timeout == 10.0
