"""hermes-recall Task 10, stage 2: search ranks BM25 across the profile index and the shared wiki with
shared collection statistics (eval_merge measurement: ``shared_df`` wins).

Integration level: real store files and FTS5; no embedder (BM25 only)."""

import pytest
from rc_search_corpus import World


@pytest.fixture
def world(recall_home):
    w = World(recall_home)
    yield w
    w.close()


def _search(world, query, **kw):
    from hermes_recall.search import search

    return search(world, profile="default", scope={"kind": "general", "project_id": None}, query=query, **kw)


def test_restore_profile_chunk_beats_sparse_wiki_chunk_at_k1(world):
    world.doc("default", "strong.md", "restore restore restore restore")
    world.doc("shared-wiki", "weak.md", "restore a b c", kind="wiki", scope="wiki:shared")
    for i in range(10):  # unrelated pages that change only the wiki's own document frequency
        world.doc("shared-wiki", "w%d.md" % i, "x y z w", kind="wiki", scope="wiki:shared")

    result = _search(world, "restore", k=1)

    assert [h.ref for h in result.hits] == ["strong.md"]
    assert result.hits[0].channels == ("bm25",)


def test_shared_bm25_keeps_the_scope_filter(world):
    world.doc("default", "other.md", "restore restore restore restore", scope="project:b", project_id="b")
    world.doc("default", "mine.md", "restore notes of the bot bank")
    world.doc("shared-wiki", "weak.md", "restore a b c", kind="wiki", scope="wiki:shared")

    result = _search(world, "restore", k=8)

    assert sorted(h.ref for h in result.hits) == ["mine.md", "weak.md"]


def test_shared_bm25_ranks_past_each_index_local_top_candidates(world):
    for i in range(50):  # locally "alpha" is rarer than "beta", so the profile's own top 50 is all alpha
        world.doc("default", "a%d.md" % i, "alpha")
    for i in range(60):
        world.doc("default", "b%d.md" % i, "beta")
    for i in range(200):  # with the wiki, alpha is in most chunks and beta is the rare, decisive term
        world.doc("shared-wiki", "w%d.md" % i, "alpha", kind="wiki", scope="wiki:shared")

    result = _search(world, "alpha beta", k=1)

    assert result.hits[0].ref.startswith("b")


def test_underscored_identifier_is_scored_as_the_phrase_fts5_matches(world, tmp_path):
    from hermes_recall.chunker import Chunk
    from hermes_recall.search import SHARED_WIKI, _bm25, bm25_shared
    from hermes_recall.store import Source, open_index

    texts = {"default": {"two.md": "foo bar foo bar x x"}, SHARED_WIKI: {"one.md": "foo bar bar bar foo foo"}}
    for i in range(6):
        texts[SHARED_WIKI]["f%d.md" % i] = "x y z w"
    for name, docs in texts.items():
        for ref, text in docs.items():
            world.doc(name, ref, text)
    pools = [(name, world(name)) for name in texts]
    one = open_index(tmp_path, "one")  # the oracle: the same chunk bodies in one FTS5 table
    try:
        for _, idx in pools:
            for ref, header, text in idx.rows("SELECT s.ref, c.header, c.text FROM chunks c JOIN sources s ON s.id = c.source_id"):
                one.put_source(Source("bank", ref, "general", None, "t", ref, 0.0), [Chunk(0, "1-1", header, text)]).result()
        ours = [(key, world(name).chunks([cid])[cid].ref) for key, name, cid in bm25_shared(pools, "foo_bar", None)]
        theirs = [(rank, one.chunks([cid])[cid].ref) for cid, rank in _bm25(one, "foo_bar", None)]
    finally:
        one.close()

    assert [ref for _, ref in ours] == ["two.md", "one.md"] == [ref for _, ref in theirs]
    assert [key for key, _ in ours] == pytest.approx([rank for rank, _ in theirs], abs=1e-6)


class _WriteAfterTotals:
    """An index whose first read of FTS5's averages record is followed by an indexer write, as when the
    indexer commits between two statements of one search."""

    def __init__(self, idx, write):
        self._idx, self._write = idx, write

    def rows(self, sql, args=()):
        out = self._idx.rows(sql, args)
        if self._write and "chunks_fts_data" in sql:
            self._write, write = None, self._write
            write()
        return out


def test_shared_bm25_reads_rows_and_df_in_one_snapshot_under_a_concurrent_write(world):
    from hermes_recall.search import bm25_shared

    world.doc("default", "first.md", "restore restore")

    def write():
        for i in range(3):  # df("restore") would reach 4 against a stale N of 1: log of a negative number
            world.doc("default", "late%d.md" % i, "restore")

    pools = [("default", _WriteAfterTotals(world("default"), write))]
    found = bm25_shared(pools, "restore", None)

    assert [world("default").chunks([cid])[cid].ref for _, _, cid in found] == ["first.md"]
