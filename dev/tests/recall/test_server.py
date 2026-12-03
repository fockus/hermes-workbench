"""hermes-recall HTTP service (spec Task 6; REQ-018, REQ-019, REQ-026, REQ-029): a real server on an
ephemeral loopback port over a temporary HERMES_HOME, with the real store, indexer and search; only the
embedder stands for ONNX (rc_search_corpus.FakeEmbedder)."""

import http.client
import json
import threading
import time
from contextlib import contextmanager

import pytest
from rc_search_corpus import DIMS, FakeEmbedder
from rc_world import add_session, msg, write


class Recorder(FakeEmbedder):
    """Counts unloads; with ``gate`` set, ``embed_documents`` waits for it (a rebuild still running)."""

    def __init__(self, model_id="fake/a", gate=None):
        super().__init__(model_id=model_id)
        self.gate, self.unloads = gate, 0

    def embed_documents(self, texts):
        if self.gate is not None:
            self.gate.wait(30)
        return super().embed_documents(texts)

    def unload(self):
        self.unloads += 1


class Stepped(Recorder):
    """Each ``embed_documents`` call waits for one permit, or for none once ``free`` is set."""

    def __init__(self):
        super().__init__()
        self.permits, self.free, self.calls = threading.Semaphore(0), threading.Event(), 0

    def embed_documents(self, texts):
        self.calls += 1
        while not self.free.is_set() and not self.permits.acquire(timeout=0.05):
            pass
        return super().embed_documents(texts)


def eventually(fn, timeout=8.0):
    deadline = time.perf_counter() + timeout
    while not (value := fn()) and time.perf_counter() < deadline:
        time.sleep(0.05)
    return value


def call(srv, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
    raw = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
    sent = {"Content-Type": "application/json"} if raw is not None else {}
    sent.update(headers or {})
    try:
        conn.request(method, path, body=raw, headers=sent)
        response = conn.getresponse()
        return response.status, json.loads(response.read() or b"null")
    finally:
        conn.close()


@contextmanager
def serve(home, wait=True, **kw):
    from hermes_recall.server import create_server

    srv = create_server(home, port=0, **kw)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        assert not wait or eventually(lambda: call(srv, "GET", "/v1/status")[0] == 200)
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(5)


def search(srv, query, k=8, **extra):
    return call(srv, "POST", "/v1/search", {"profile": "default", "scope": {"kind": "general", "project_id": None},
                                            "query": query, "k": k, **extra})


def found(srv, query, needle):
    return eventually(lambda: [h for h in search(srv, query)[1]["hits"] if needle in h["fragment"]])


def test_every_endpoint_answers_with_its_shape(recall_home):
    write(recall_home / ".memory-bank" / "notes" / "otter.md", "# Otter\nthe otter dam inspection\n")
    with serve(recall_home, embedder=Recorder()) as srv:
        turn = {"profile": "default", "session_id": "s1", "project_id": None, "messages": [
            {"role": "user", "text": "where is the quokka ledger", "ts": time.time()},
            {"role": "tool", "text": "listing", "ts": time.time()},
            {"role": "assistant", "text": "in billing", "ts": time.time()}]}
        summary = {"profile": "default", "session_id": "s1", "summary": "the quokka summary"}

        assert srv.server_address[0] == "127.0.0.1"
        assert call(srv, "POST", "/v1/index/turn", turn) == (202, {"queued": 2})
        assert call(srv, "POST", "/v1/index/session-end", summary) == (202, {"queued": 1})
        assert call(srv, "POST", "/v1/index/compaction", summary) == (202, {"queued": 1})
        (bank,) = found(srv, "otter dam", "otter")
        assert found(srv, "quokka ledger", "quokka ledger") and found(srv, "quokka summary", "summary")
        code, body = search(srv, "otter dam")
        status = call(srv, "GET", "/v1/status")[1]
        removed = call(srv, "DELETE", "/v1/sessions/s1?profile=default")

    assert code == 200 and set(body) == {"hits", "model", "degraded"} and body["model"] == "fake/a"
    assert bank["source"] == "memory_bank" and bank["lines"] == [1, 2] and isinstance(bank["channels"], list)
    assert set(bank) == {"source", "ref", "lines", "scope", "fragment", "score", "channels"}
    assert removed[0] == 200 and removed[1]["removed"] >= 3
    assert {"model", "loaded", "missing", "indexes", "rebuild", "eval"} <= set(status)
    assert status["eval"] == {} and status["rebuild"]["state"] == "idle"
    default = next(i for i in status["indexes"] if i["profile"] == "default")
    assert [i["profile"] for i in status["indexes"]] == ["default", "shared-wiki"]
    assert default["chunks"] >= 1 and default["sources"] >= 1 and default["last_error"] is None
    assert default["last_indexed"].startswith(time.strftime("%Y-"))


def test_unavailable_until_the_start_up_catch_up_is_done(recall_home, monkeypatch):
    from hermes_recall import sources

    held, real = threading.Event(), sources.sessions
    monkeypatch.setattr(sources, "sessions", lambda *a, **k: (held.wait(10), real(*a, **k))[1])
    add_session(recall_home, "s1", [msg("user", "hello")])
    with serve(recall_home, wait=False) as srv:
        before = call(srv, "GET", "/v1/status"), search(srv, "hello")
        held.set()
        ready = eventually(lambda: call(srv, "GET", "/v1/status")[0] == 200)

    assert before == ((503, {"error": "recall_unavailable"}),) * 2
    assert ready


def test_boundary_refusals_name_their_reason(recall_home):
    (recall_home / "profiles" / "shared-wiki").mkdir(parents=True)
    good = {"profile": "default", "session_id": "s1", "project_id": None, "messages": []}
    refusals = [
        ("/v1/search", {"profile": "Bad!", "query": "q"}, 400),
        ("/v1/search", {"profile": "ghost", "query": "q"}, 400),
        ("/v1/search", {"profile": "shared-wiki", "query": "q"}, 400),
        ("/v1/search", {"profile": "default", "query": "q", "k": 21}, 400),
        ("/v1/search", {"profile": "default", "query": "q", "k": -1}, 400),
        ("/v1/search", {"profile": "default", "query": "q", "k": "3"}, 400),
        ("/v1/search", {"profile": "default", "query": 7}, 400),
        ("/v1/search", {"profile": "default", "query": "q", "all_scopes": "false"}, 400),
        ("/v1/search", {"profile": "default", "query": "q", "k": 3, "embed_only": True}, 400),
        ("/v1/search", ["not", "an", "object"], 400),
        ("/v1/search", b"{not json", 400),
        ("/v1/index/turn", {**good, "session_id": ""}, 400),
        ("/v1/index/turn", {**good, "session_id": "s" * 201}, 400),
        ("/v1/index/turn", {**good, "messages": "hello"}, 400),
        ("/v1/index/turn", {**good, "messages": [{"role": "user", "text": "x"}]}, 400),
        ("/v1/index/session-end", {"profile": "default", "session_id": "s1", "summary": 3}, 400),
        ("/v1/search", b'{"profile": "default", "query": "' + b"x" * (1 << 20) + b'"}', 413),
    ]
    with serve(recall_home) as srv:
        answers = [call(srv, "POST", path, body) for path, body, _ in refusals]
        typed = call(srv, "POST", "/v1/search", b"{}", {"Content-Type": "text/plain"})
        origin = call(srv, "GET", "/v1/status", headers={"Origin": "http://127.0.0.1"})
        rebound = call(srv, "GET", "/v1/status", headers={"Host": "evil.example:%d" % srv.server_address[1]})
        local = call(srv, "GET", "/v1/status", headers={"Host": "localhost:%d" % srv.server_address[1]})
        bad_delete = call(srv, "DELETE", "/v1/sessions/s1?profile=ghost")

    for (path, body, code), (got, out) in zip(refusals, answers):
        assert got == code and isinstance(out.get("error"), str), (path, str(body)[:80], got, out)
    assert typed[0] == 415 and origin[0] == 403 and rebound[0] == 403 and local[0] == 200
    assert bad_delete[0] == 400


def test_embed_only_returns_the_query_vector(recall_home):
    with serve(recall_home, embedder=Recorder()) as srv:
        code, body = search(srv, "quokka", k=0, embed_only=True)

    assert code == 200 and body["hits"] == [] and body["model"] == "fake/a"
    assert len(body["embedding"]) == DIMS and isinstance(body["degraded"], bool)


def test_model_change_rebuilds_in_the_background_with_progress(recall_home):
    for name in ("otter", "heron", "lynx"):
        write(recall_home / ".memory-bank" / ("%s.md" % name), "# %s\nthe %s field report\n" % (name, name))
    with serve(recall_home, embedder=Recorder("fake/a")) as srv:
        assert eventually(lambda: not search(srv, "otter field")[1]["degraded"])
    gate = threading.Event()
    try:
        with serve(recall_home, embedder=Recorder("fake/b", gate=gate)) as srv:
            during, status = search(srv, "otter field")[1], call(srv, "GET", "/v1/status")[1]
            gate.set()
            done = eventually(lambda: call(srv, "GET", "/v1/status")[1]["rebuild"]["state"] == "done"
                              and not search(srv, "otter field")[1]["degraded"])
            from hermes_recall.store import open_index

            index = open_index(recall_home, "default")
            stored = index.rows("SELECT DISTINCT model_id FROM vectors"), index.model_id()
            index.close()
    finally:
        gate.set()

    assert during["hits"] and during["degraded"] is True
    assert status["model"] == "fake/b" and status["rebuild"]["state"] == "running"
    assert status["rebuild"]["index"] == "default" and 0 <= status["rebuild"]["progress"] <= 1
    assert done and stored == ([("fake/b",)], "fake/b")


def test_a_queued_write_runs_between_embedding_batches(recall_home):
    for i in range(40):  # a backlog of several embedding batches
        write(recall_home / ".memory-bank" / ("n%02d.md" % i), "# Note %d\nthe field note number %d\n" % (i, i))
    embedder = Stepped()
    with serve(recall_home, embedder=embedder) as srv:
        try:
            assert eventually(lambda: embedder.calls >= 1)
            job = srv.engine.submit("default", lambda: "ran")
            embedder.permits.release()
            ran = job.result(5)
        finally:
            embedder.free.set()

    assert ran == "ran"


def test_a_chunk_written_while_the_rebuild_switches_models_gets_a_vector(recall_home, monkeypatch):
    from hermes_recall.indexer import Indexer
    from hermes_recall.server_rebuild import Rebuild

    write(recall_home / ".memory-bank" / "otter.md", "# Otter\nthe otter field report\n")
    ix = Indexer(recall_home, embedder=Recorder("fake/a"))
    try:
        ix.reconcile("default")
        ix.embed_pending()
        index, real, late = ix.index("default"), ix.index("default").missing_vectors, []

        def missing(model, limit=256):  # a live turn lands right after the rebuild's last empty check
            found = real(model, limit)
            if not found and not late:
                late.append(ix.index_turn("default", "s-late", None, [{"role": "user", "text": "late heron", "ts": 1.0}]))
            return found
        monkeypatch.setattr(index, "missing_vectors", missing)
        rebuild = Rebuild(threading.Event())
        assert rebuild.start(Recorder("fake/b"), [("default", index)], lambda name, error: None)
        rebuild.join(10)

        assert late == [1] and rebuild.state()["state"] == "done" and index.model_id() == "fake/b"
        assert real("fake/b", 10) == []
    finally:
        ix.close()


def test_idle_model_unloads_after_30_minutes_with_no_request(recall_home, monkeypatch):
    write(recall_home / ".memory-bank" / "ibex.md", "# Ibex\nthe ibex grazing note\n")
    embedder, offset, real = Recorder(), [0.0], time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real() + offset[0])
    with serve(recall_home, embedder=embedder) as srv:
        found(srv, "ibex grazing", "ibex")
        loaded = call(srv, "GET", "/v1/status")[1]["loaded"]
        offset[0] += 30 * 60 + 1
        unloaded = eventually(lambda: embedder.unloads >= 1, 8)
        after = call(srv, "GET", "/v1/status")[1]["loaded"]

    assert loaded is True and unloaded and after is False


@pytest.mark.parametrize("content, expected", [
    ({"frida": {"top5": 0.8, "p95_ms": 41.5, "peak_mb": 612}}, {"frida": {"top5": 0.8, "p95_ms": 41.5, "peak_mb": 612}}),
    (["not", "an", "object"], {}),
])
def test_status_reports_eval_json(recall_home, content, expected):
    write(recall_home / "recall" / "eval.json", json.dumps(content))
    with serve(recall_home) as srv:
        assert call(srv, "GET", "/v1/status")[1]["eval"] == expected


def test_missing_model_files_serve_bm25_only_and_status_says_why(recall_home):
    from hermes_recall.server import open_embedder

    write(recall_home / ".memory-bank" / "otter.md", "# Otter\nthe otter dam inspection\n")
    embedder, missing = open_embedder("frida")
    with serve(recall_home, embedder=embedder, missing=missing) as srv:
        status = call(srv, "GET", "/v1/status")[1]
        hits = found(srv, "otter dam", "otter")
        degraded = search(srv, "otter dam")[1]["degraded"]

    assert embedder is None and status["model"] is None and status["loaded"] is False
    assert any("model.onnx" in reason for reason in status["missing"])
    assert hits and degraded is True
