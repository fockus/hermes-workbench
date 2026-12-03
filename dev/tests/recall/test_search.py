"""hermes-recall Task 5: hybrid search (BM25 + dense, RRF k=60), scopes, one wiki hop, optional reranker.

Integration level: real store files, FTS5 and numpy cosine; only the embedder and the reranker are fakes."""

import pytest
from rc_search_corpus import FakeEmbedder, Vanishing, World

PROJECT_A = {"kind": "project", "project_id": "a"}
GENERAL = {"kind": "general", "project_id": None}


@pytest.fixture
def world(recall_home):
    w = World(recall_home)
    yield w
    w.close()


def _search(world, query, scope=GENERAL, indexes=None, **kw):
    from hermes_recall.search import search

    return search(indexes or world, profile="default", scope=scope, query=query, **kw)


def _refs(result):
    return [h.ref for h in result.hits]


def _scoped_corpus(world):
    world.doc("default", "a/notes/otter.md", "# Otter\n\notter notes of project a", scope="project:a", project_id="a")
    world.doc("default", "b/notes/otter.md", "# Otter\n\notter notes of project b", scope="project:b", project_id="b")
    world.doc("default", "bank/otter.md", "# Otter\n\notter notes of the bot bank")
    world.doc("shared-wiki", "wiki/otter.md", "# Otter\n\notter wiki page", kind="wiki", scope="wiki:shared")
    embedder = FakeEmbedder()
    world.embed("default", embedder)
    world.embed("shared-wiki", embedder)
    return embedder


# --- scopes (REQ-009, REQ-010) ----------------------------------------------------------------------

def test_search_from_project_returns_project_and_shared_wiki_only(world):
    embedder = _scoped_corpus(world)

    result = _search(world, "otter", PROJECT_A, embedder=embedder)

    assert sorted(_refs(result)) == ["a/notes/otter.md", "wiki/otter.md"]
    assert {h.scope for h in result.hits} == {"project:a", "wiki:shared"}
    assert all({"bm25", "dense"} <= set(h.channels) for h in result.hits)
    assert result.degraded is False and result.model == embedder.model_id


def test_search_from_folder_scope_uses_project_slug(world):
    embedder = _scoped_corpus(world)

    result = _search(world, "otter", {"kind": "folder", "project_id": "b"}, embedder=embedder)

    assert sorted(_refs(result)) == ["b/notes/otter.md", "wiki/otter.md"]


def test_search_outside_projects_returns_general_and_shared_wiki_only(world):
    embedder = _scoped_corpus(world)

    result = _search(world, "otter", GENERAL, embedder=embedder)

    assert sorted(_refs(result)) == ["bank/otter.md", "wiki/otter.md"]


def test_all_scopes_returns_every_scope_of_the_profile(world):
    embedder = _scoped_corpus(world)

    result = _search(world, "otter", PROJECT_A, all_scopes=True, embedder=embedder)

    assert {h.scope for h in result.hits} == {"project:a", "project:b", "general", "wiki:shared"}


def test_hit_carries_source_lines_and_the_whole_passage(world):
    world.doc("default", "bank/long.md", "# Long\n\nyak " + "word " * 150 + "answer")

    hit = _search(world, "yak").hits[0]

    assert (hit.source, hit.ref, hit.scope) == ("bank", "bank/long.md", "general")
    assert hit.lines == (1, 3)
    assert hit.fragment.startswith("# Long") and hit.fragment.endswith("answer")


def test_since_is_applied_before_the_candidate_cut(world):
    from hermes_recall.chunker import chunk_document
    from hermes_recall.store import Source

    def put(ref, day, text):
        chunks = chunk_document(text, source="bank", ref=ref, date=day, scope="general").chunks
        world("default").put_source(Source("bank", ref, "general", None, "test", ref, 0.0), chunks).result()

    for i in range(60):  # more and better matches than one channel keeps, all too old
        put("old-%02d.md" % i, "2026-01-01", "puffin puffin puffin")
    put("new.md", "2026-06-01", "a puffin seen once among many other birds of the northern coast")

    assert _refs(_search(world, "puffin", since="2026-05-01")) == ["new.md"]


def test_compaction_summaries_only_fill_places_the_turns_left(world):
    world.doc("default", "s1", "walrus summary walrus walrus", kind="compaction")
    world.doc("default", "s1", "the walrus question of that day", kind="session")

    assert [h.source for h in _search(world, "walrus", k=1).hits] == ["session"]
    assert [h.source for h in _search(world, "walrus", k=2).hits] == ["session", "compaction"]


# --- RRF (REQ-011) ----------------------------------------------------------------------------------

def test_rrf_chunk_second_in_bm25_and_first_in_dense_beats_bm25_only_first(world, monkeypatch):
    monkeypatch.setattr("hermes_recall.search.RECENCY_WEIGHT", 0.0)  # the fused score alone
    embedder = FakeEmbedder(fixed={"second": (1.0, 0.0), "third": (0.6, 0.8), "zebra": (1.0, 0.0)})
    only_bm25 = world.doc("default", "bank/one.md", "zebra zebra zebra first")
    world.doc("default", "bank/two.md", "zebra zebra grass second")
    world.doc("default", "bank/three.md", "grass grass grass third")
    world.embed("default", embedder, skip=tuple(only_bm25))  # one.md has no vector yet: BM25 only

    result = _search(world, "zebra", embedder=embedder)

    assert _refs(result) == ["bank/two.md", "bank/one.md", "bank/three.md"]
    assert [h.score for h in result.hits] == pytest.approx([1 / 7 + 1 / 6, 1 / 6, 1 / 7])
    assert [h.channels for h in result.hits] == [("bm25", "dense"), ("bm25",), ("dense",)]
    assert result.degraded is False


# --- wiki hop (REQ-011) -----------------------------------------------------------------------------

def _wiki(world, ref, text):
    return world.doc("shared-wiki", ref, text, kind="wiki", scope="wiki:shared")


def test_wiki_hop_adds_linked_pages_once_with_graph_channel(world):
    _wiki(world, "/w/wiki/page-a.md", "# Kiwi\n\nkiwi orchard, see [Irrigation](page-b.md), [[page-b]] and "
                                      "[Drains](sub/drains.md)")
    _wiki(world, "/w/wiki/page-b.md", "# Irrigation\n\nschedule for the dry season")
    _wiki(world, "/w/wiki/sub/drains.md", "# Drains\n\nclay pipes")

    result = _search(world, "kiwi")

    assert _refs(result) == ["/w/wiki/page-a.md", "/w/wiki/page-b.md", "/w/wiki/sub/drains.md"]
    a, b, drains = result.hits
    assert b.channels == ("graph",) and drains.channels == ("graph",)
    assert b.score < a.score and drains.score < a.score


def test_wiki_hop_marks_a_linked_page_dense_also_found_with_graph(world):
    _wiki(world, "/w/wiki/page-a.md", "# Kiwi\n\nkiwi orchard, see [[page-b]]")
    _wiki(world, "/w/wiki/page-b.md", "# Irrigation\n\nschedule for the dry season")
    embedder = FakeEmbedder()
    world.embed("shared-wiki", embedder)

    result = _search(world, "kiwi", embedder=embedder)

    b = [h for h in result.hits if h.ref == "/w/wiki/page-b.md"]
    assert len(b) == 1 and "dense" in b[0].channels and "graph" in b[0].channels


def test_link_from_a_non_wiki_hit_is_not_followed(world):
    world.doc("default", "bank/kiwi.md", "# Kiwi\n\nkiwi note, see [[page-c]]")
    world.doc("default", "wiki/page-c.md", "# Zucchini\n\nzucchini bed", kind="wiki")

    result = _search(world, "kiwi")

    assert _refs(result) == ["bank/kiwi.md"]


def test_wiki_hop_never_leaves_the_scope_set(world):
    world.doc("default", "wiki/a.md", "# Kiwi\n\nkiwi page, see [[b]]", kind="wiki")
    world.doc("default", "wiki/b.md", "# Bee\n\nbee page", kind="wiki", scope="project:b", project_id="b")

    assert _refs(_search(world, "kiwi")) == ["wiki/a.md"]


# --- degraded mode ----------------------------------------------------------------------------------

def test_no_vectors_degrades_to_bm25(world):
    world.doc("default", "bank/otter.md", "# Otter\n\notter notes")
    embedder = FakeEmbedder()

    result = _search(world, "otter", embedder=embedder)

    assert result.degraded is True and result.model == embedder.model_id
    assert _refs(result) == ["bank/otter.md"] and result.hits[0].channels == ("bm25",)


def test_model_id_mismatch_degrades_to_bm25_without_embedding(world):
    world.doc("default", "bank/otter.md", "# Otter\n\notter notes")
    world.embed("default", FakeEmbedder(model_id="old/model@1"))
    embedder = FakeEmbedder()

    result = _search(world, "otter", embedder=embedder)

    assert result.degraded is True and embedder.queries == []
    assert _refs(result) == ["bank/otter.md"] and result.hits[0].channels == ("bm25",)


def test_no_embedder_degrades_with_no_model(world):
    world.doc("default", "bank/otter.md", "# Otter\n\notter notes")

    result = _search(world, "otter")

    assert (result.degraded, result.model, _refs(result)) == (True, None, ["bank/otter.md"])


# --- reranker (REQ-012) and k -----------------------------------------------------------------------

def _tapirs(world, n=25):
    for i in range(n):
        world.doc("default", "bank/tapir-%02d.md" % i, "# Tapir\n\ntapir survey number %d %s" % (i, "forest " * i))


def test_reranker_reorders_the_top_30_fused_hits(world):
    _tapirs(world, 40)
    plain = _refs(_search(world, "tapir survey", k=10))
    seen = []

    def reranker(query, fragments):
        seen.append(list(fragments))
        return [float(i) for i in range(len(fragments))]  # the 30th fused hit scores highest

    ranked = _search(world, "tapir survey", k=10, reranker=reranker)

    assert len(seen) == 1 and len(seen[0]) == 30
    assert ranked.hits[0].fragment == seen[0][-1]
    assert _refs(ranked) != plain and len(ranked.hits) == 10


def test_a_failing_reranker_leaves_the_fused_order(world):
    _tapirs(world)

    def broken(query, fragments):
        raise RuntimeError("model file damaged")

    assert _refs(_search(world, "tapir survey", reranker=broken)) == _refs(_search(world, "tapir survey"))


def test_without_reranker_the_rrf_order_stays(world):
    _tapirs(world)

    result = _search(world, "tapir survey", k=10)

    scores = [h.score for h in result.hits]
    assert scores == sorted(scores, reverse=True) and len(scores) == 10


def test_k_above_20_is_clamped(world):
    _tapirs(world)

    assert len(_search(world, "tapir survey", k=50).hits) == 20


def test_k_zero_returns_no_hits(world):
    _tapirs(world)

    assert _search(world, "tapir survey", k=0).hits == []


# --- fix round 1 (review RC-SRCH round 1) -----------------------------------------------------------

def test_rrf_ranks_each_channel_across_both_indexes(world):
    embedder = FakeEmbedder(fixed={"lynx": (1.0, 0.0), "alpha": (0.0, 1.0), "beta": (1.0, 0.0)})
    world.doc("default", "bank/alpha.md", "alpha notes")
    _wiki(world, "wiki/beta.md", "beta notes")
    world.embed("default", embedder)
    world.embed("shared-wiki", embedder)

    result = _search(world, "lynx", k=1, embedder=embedder)

    assert _refs(result) == ["wiki/beta.md"]


def test_scope_without_vectors_degrades_although_another_scope_has_them(world):
    world.doc("default", "a/otter.md", "# Otter\n\notter of a", scope="project:a", project_id="a")
    skip = world.doc("default", "b/otter.md", "# Otter\n\notter of b", scope="project:b", project_id="b")
    embedder = FakeEmbedder()
    world.embed("default", embedder, skip=tuple(skip))

    result = _search(world, "otter", {"kind": "project", "project_id": "b"}, embedder=embedder)

    assert _refs(result) == ["b/otter.md"] and result.hits[0].channels == ("bm25",)
    assert result.degraded is True
    empty = _search(world, "zzqx", {"kind": "project", "project_id": "b"}, embedder=embedder)  # vectors only in a
    assert empty.hits == [] and empty.degraded is True


def test_wiki_link_resolves_inside_the_source_pages_own_scope(world):
    world.doc("default", "a/wiki/Setup.md", "# Setup\n\nsetup of a", kind="wiki", scope="project:a", project_id="a")
    world.doc("default", "b/wiki/Setup.md", "# Setup\n\nsetup of b", kind="wiki", scope="project:b", project_id="b")
    world.doc("default", "b/wiki/Kiwi.md", "# Kiwi\n\nkiwi page, see [[Setup]]", kind="wiki", scope="project:b",
              project_id="b")

    result = _search(world, "kiwi", {"kind": "project", "project_id": "b"})

    assert _refs(result) == ["b/wiki/Kiwi.md", "b/wiki/Setup.md"]


def test_wiki_hop_marks_a_page_found_through_another_chunk_instead_of_adding_it(world):
    _wiki(world, "/w/wiki/a.md", "# Kiwi\n\nkiwi page, see [[b]]")
    ids = _wiki(world, "/w/wiki/b.md", "# Bee\n\n" + "bee hive frames and wax cells\n" * 400 + "\n## Tail\n\nkiwi tail")
    assert len(ids) >= 2

    result = _search(world, "kiwi")

    b = [h for h in result.hits if h.ref == "/w/wiki/b.md"]
    assert len(b) == 1 and "graph" in b[0].channels and "bm25" in b[0].channels


def test_markdown_link_with_percent_escape_is_resolved(world):
    _wiki(world, "/w/wiki/kiwi.md", "# Kiwi\n\nkiwi, see [guide](Build%20Guide.md)")
    _wiki(world, "/w/wiki/Build Guide.md", "# Build\n\nsteps")

    assert _refs(_search(world, "kiwi")) == ["/w/wiki/kiwi.md", "/w/wiki/Build Guide.md"]


def test_chunk_replaced_or_rescoped_during_search_is_skipped(world):
    gone = world.doc("default", "bank/otter-1.md", "# Otter\n\notter one")
    moved = world.doc("default", "bank/otter-3.md", "# Otter\n\notter three")
    world.doc("default", "bank/otter-2.md", "# Otter\n\notter two")
    world.doc("default", "wiki/kiwi.md", "# Kiwi\n\nkiwi otter, see [[page]]", kind="wiki")
    gone += world.doc("default", "wiki/page.md", "# Page\n\nlinked page", kind="wiki")

    def indexes(name):
        if name != "default":
            return world(name)
        return Vanishing(world(name), gone, rescope=dict.fromkeys(moved, "project:b"))

    result = _search(world, "otter", indexes=indexes)

    assert sorted(_refs(result)) == ["bank/otter-2.md", "wiki/kiwi.md"]

