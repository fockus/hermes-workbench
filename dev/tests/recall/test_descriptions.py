"""hermes-recall: descriptions lead search to the passages of the source they describe; pages can opt out."""

import pytest
from rc_search_corpus import FakeEmbedder, World
from rc_world import add_session, msg, write

GENERAL = {"kind": "general", "project_id": None}


@pytest.fixture
def world(recall_home):
    w = World(recall_home)
    yield w
    w.close()


def _search(world, query, **kw):
    from hermes_recall.search import search

    return search(world, profile="default", scope=GENERAL, query=query, **kw).hits


def test_a_matching_description_lifts_the_closest_passage_of_its_source_and_is_no_hit(world):
    embedder = FakeEmbedder(fixed={"gauge": (0.0, 0.8, 0.6), "filler": (0.6, 0.0, 0.8), "other": (0.5, 0.0, 0.0, 0.8),
                                   "pressure": (1.0, 0.0, 0.0), "described": (0.9, 0.4, 0.0)})
    world.doc("default", "s1", "a gauge reading", kind="session")
    world.doc("default", "s2", "filler talk", kind="session")
    world.doc("default", "s3", "other talk", kind="session")
    world.embed("default", embedder)
    before = [h.ref for h in _search(world, "pressure", embedder=embedder)]
    world.doc("default", "s1", "described", kind="description")
    world.embed("default", embedder)

    hits = _search(world, "pressure", embedder=embedder)

    assert before[0] != "s1" and hits[0].ref == "s1"
    assert {h.source for h in hits} == {"session"} and all("described" not in h.fragment for h in hits)


def test_a_description_never_leads_outside_the_scope(world):
    embedder = FakeEmbedder(fixed={"described": (1.0, 0.0), "pressure": (1.0, 0.0), "gauge": (0.0, 1.0)})
    world.doc("default", "s1", "a gauge reading", kind="session", scope="project:a", project_id="a")
    world.doc("default", "s1", "described", kind="description")
    world.embed("default", embedder)

    assert _search(world, "pressure", embedder=embedder) == []


def test_front_matter_is_read_and_blanked_without_moving_lines():
    from hermes_recall.sources import front_matter

    text = "---\nid: m1\nrecall: off\nsources:\n  - ref: x\n---\n# Title\n"

    fields, body = front_matter(text)

    assert fields == {"id": "m1", "recall": "off"}
    assert body.splitlines().index("# Title") == text.splitlines().index("# Title")
    assert front_matter("---\nnever closed\n") == ({}, "---\nnever closed\n")


def test_reconcile_indexes_descriptions_under_their_ref_and_skips_pages_that_opt_out(recall_home):
    from hermes_recall.indexer import Indexer

    add_session(recall_home, "s1", [msg("user", "hello quokka")])
    write(recall_home / "llm-wiki" / "descriptions" / "a.md",
          "---\ndescribes: s1\n---\n# Quokka talk\n\n## Greeting\n\nsaid hello\n\n## Ledger\n\ncounted beans\n")
    write(recall_home / "llm-wiki" / "descriptions" / "gone.md", "---\ndescribes: s-gone\n---\n# Deleted talk\n\nbeans\n")
    write(recall_home / "llm-wiki" / "wiki" / "card.md", "---\nid: m1\n---\n# Heron card\n")
    old = write(recall_home / "llm-wiki" / "wiki" / "old.md", "---\nid: m2\n---\n# Ibis card\n")
    ix = Indexer(recall_home)
    try:
        ix.catch_up()
        index, wiki = ix.index("default"), ix.index("shared-wiki")
        assert index.rows("SELECT ref FROM sources WHERE kind = 'description'") == [("s1",)]
        assert index.rows("SELECT COUNT(*) FROM chunks c JOIN sources s ON s.id = c.source_id "
                          "WHERE s.kind = 'description'") == [(2,)]  # one per topic
        assert wiki.fts("heron") and wiki.fts("ibis") and not wiki.fts("m1")

        write(old, "---\nid: m2\nrecall: off\n---\n# Ibis card\n")
        ix.reconcile("default")
        assert wiki.fts("heron") and not wiki.fts("ibis")

        ix.delete_session("default", "s1")
        ix.reconcile("default")
        assert index.rows("SELECT COUNT(*) FROM sources") == [(0,)]
    finally:
        ix.close()
