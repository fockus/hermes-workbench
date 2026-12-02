"""hermes-recall Task 2: the SQLite store (FTS5 + vectors, WAL, one write queue per index)."""

import sqlite3
import threading

import pytest


def _source(ref="notes/a.md", **kw):
    from hermes_recall.store import Source

    values = dict(kind="bank", ref=ref, scope="general", project_id=None, machine="mac", hash="h1", mtime=1.0)
    values.update(kw)
    return Source(**values)


def _chunk(ordinal, text, header="[bank · notes/a.md · 2026-11-23 · general]"):
    from hermes_recall.chunker import Chunk

    return Chunk(ordinal=ordinal, lines="%d-%d" % (ordinal + 1, ordinal + 1), header=header, text=text)


@pytest.fixture
def index(recall_home):
    from hermes_recall.store import open_index

    idx = open_index(recall_home, "default")
    yield idx
    idx.close()


def _texts(idx):
    return [t for (t,) in idx.rows("SELECT text FROM chunks ORDER BY ordinal")]


# --- store -----------------------------------------------------------------------------------------

def test_put_source_inserted_chunks_found_by_fts(index):
    index.put_source(_source(), [_chunk(0, "the okapi field note"), _chunk(1, "unrelated text")]).result()

    hits = index.fts("okapi field")

    assert len(hits) == 1
    assert index.chunks(hits)[hits[0]].text == "the okapi field note"


def test_fts_matches_header_terms(index):
    index.put_source(_source(), [_chunk(0, "body only", header="[bank · notes/zebra.md · 2026-11-23 · general]")]).result()

    assert len(index.fts("zebra")) == 1


def test_fts_query_with_syntax_characters_is_safe(index):
    index.put_source(_source(), [_chunk(0, "plain words")]).result()

    assert index.fts('"OR ( NEAR* -') == []
    assert index.fts("") == []


def test_put_source_again_replaces_previous_chunks(index):
    index.put_source(_source(), [_chunk(0, "old okapi"), _chunk(1, "old tern")]).result()
    index.put_source(_source(hash="h2"), [_chunk(0, "new heron")]).result()

    assert _texts(index) == ["new heron"]
    assert index.fts("okapi") == []
    assert index.rows("SELECT hash FROM sources") == [("h2",)]


def test_delete_source_removes_chunks_fts_and_vectors(index):
    ids = index.put_source(_source(), [_chunk(0, "the okapi")]).result()
    index.put_source(_source(ref="notes/b.md"), [_chunk(0, "the tern")]).result()
    index.set_vectors("fake/m", [(ids[0], [1.0, 0.0])]).result()

    removed = index.delete_source("bank", "notes/a.md").result()

    assert removed == 1
    assert _texts(index) == ["the tern"]
    assert index.fts("okapi") == []
    assert index.vectors("fake/m")[0] == []


def test_source_note_is_recorded(index):
    index.put_source(_source(), [], note="binary: skipped").result()

    assert index.rows("SELECT note FROM sources") == [("binary: skipped",)]


def test_index_file_is_per_profile_and_in_wal_mode(recall_home):
    from hermes_recall.store import open_index

    for name in ("default", "shared-wiki"):
        idx = open_index(recall_home, name)
        idx.close()
        path = recall_home / "recall" / ("%s.sqlite" % name)
        conn = sqlite3.connect(str(path))
        try:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        finally:
            conn.close()


def test_concurrent_writers_are_serialized_through_one_queue(index):
    writer_threads = set()

    def put(i):
        index.submit(lambda conn: writer_threads.add(threading.get_ident())).result()
        index.put_source(_source(ref="r%d" % i), [_chunk(0, "marker qq%03dzz" % i)]).result()

    threads = [threading.Thread(target=put, args=(i,)) for i in range(24)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)

    assert len(writer_threads) == 1
    assert threading.get_ident() not in writer_threads
    assert index.rows("SELECT COUNT(*) FROM sources") == [(24,)]
    assert all(index.fts("qq%03dzz" % i) for i in range(24))


def test_failed_write_is_reported_and_queue_keeps_working(index):
    def boom(conn):
        raise RuntimeError("disk on fire")

    with pytest.raises(RuntimeError):
        index.submit(boom).result()
    index.put_source(_source(), [_chunk(0, "still alive")]).result()

    assert _texts(index) == ["still alive"]


def test_model_id_is_stored_in_index_meta_and_survives_reopen(recall_home):
    from hermes_recall.store import open_index

    idx = open_index(recall_home, "default")
    idx.set_model_id("fake/model-16").result()
    idx.close()

    again = open_index(recall_home, "default")
    try:
        assert again.model_id() == "fake/model-16"
        assert again.rows("SELECT value FROM index_meta WHERE key = 'model_id'") == [("fake/model-16",)]
    finally:
        again.close()


def test_vectors_round_trip_per_model_and_missing_list(index):
    ids = index.put_source(_source(), [_chunk(0, "one"), _chunk(1, "two")]).result()
    index.set_vectors("fake/m", [(ids[0], [0.5, 0.25, 1.0])]).result()

    got_ids, matrix = index.vectors("fake/m")

    assert got_ids == [ids[0]]
    assert matrix.shape == (1, 3) and matrix[0].tolist() == [0.5, 0.25, 1.0]
    assert [cid for cid, _ in index.missing_vectors("fake/m")] == [ids[1]]
    assert index.vectors("other/m")[0] == []


# --- review round 1 --------------------------------------------------------------------------------

def test_stale_set_vectors_after_reindex_is_dropped(index):
    old = index.put_source(_source(), [_chunk(0, "old text")]).result()
    new = index.put_source(_source(), [_chunk(0, "new text")]).result()

    index.set_vectors("m", [(old[0], [1.0, 0.0])]).result()

    assert [cid for cid, _ in index.missing_vectors("m")] == new
    assert old[0] not in index.vectors("m")[0]


def test_write_after_close_fails_instead_of_hanging(recall_home):
    from hermes_recall.store import open_index

    idx = open_index(recall_home, "default")
    idx.close()

    with pytest.raises(RuntimeError):
        idx.set_model_id("x").result(timeout=1)


def test_rows_rejects_writes(index):
    index.put_source(_source(), [_chunk(0, "kept")]).result()

    with pytest.raises(sqlite3.OperationalError):
        index.rows("DELETE FROM chunks")
    assert index.rows("SELECT count(*) FROM chunks") == [(1,)]

    index.set_model_id("m").result()  # the reader is not left inside a stale transaction

    assert index.model_id() == "m"
    assert index.rows("SELECT value FROM index_meta WHERE key = 'model_id'") == [("m",)]


@pytest.mark.parametrize("name", ["/tmp/prof", "a/b", "", ".."])
def test_index_path_rejects_names_that_are_not_one_component(recall_home, name):
    from hermes_recall.store import index_path

    with pytest.raises(ValueError):
        index_path(recall_home, name)


def test_index_path_accepts_shared_wiki(recall_home):
    from hermes_recall.store import index_path

    assert index_path(recall_home, "shared-wiki") == recall_home / "recall" / "shared-wiki.sqlite"
