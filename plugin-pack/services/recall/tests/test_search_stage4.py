"""Stage 4 of plan rag-recall-quality: near-duplicate collapse (and the conditional dense reranker).

Runs on the service runtime:

    HERMES_PYTHON_EXTRA_PATH=~/.local/share/hermes-recall/recall:~/.local/share/hermes-recall/deps \
      ~/.local/share/hermes-recall/scripts/hermes-python.sh recall/tests/test_search_stage4.py

The index holds one temporary profile index plus one shared wiki index; no embedder, so only BM25
answers unless a test passes its own ``reranker``.
"""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

from hermes_recall import search as search_mod
from hermes_recall.chunker import Chunk, header
from hermes_recall.store import Source, open_index

TODAY = time.strftime("%Y-%m-%d")
OLD = "2025-01-01"


def _source(kind: str, ref: str) -> Source:
    return Source(kind, ref, "general", None, "test", "", time.time())


def _chunk(ordinal: int, kind: str, ref: str, date: str, text: str) -> Chunk:
    return Chunk(ordinal, "%d-%d" % (ordinal + 1, ordinal + 1), header(kind, ref, date, "general"), text)


class Case(unittest.TestCase):
    """One temporary profile index plus one shared wiki index."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.indexes = {name: open_index(Path(self.tmp.name), name) for name in ("p", "shared-wiki")}

    def tearDown(self) -> None:
        for index in self.indexes.values():
            index.close()
        self.tmp.cleanup()

    def put(self, index: str, kind: str, ref: str, items: list[tuple[str, str]]) -> None:
        """One source ``ref`` of ``kind`` with ``items`` = ``(date, text)``."""
        chunks = [_chunk(n, kind, ref, date, text) for n, (date, text) in enumerate(items)]
        self.indexes[index].put_source(_source(kind, ref), chunks).result()

    def find(self, query: str, **kwargs) -> list:
        return search_mod.search(lambda name: self.indexes[name], profile="p", scope={"kind": "general"},
                                 query=query, k=8, **kwargs).hits


@unittest.skip("Stage 4 measured the near-dup pass on the frozen golden set: 47 candidates collapsed across "
               "15/17 queries, but every rank stayed the same (top@1 0.6471, top@3 0.8824, MRR 0.7843), so the "
               "pass was reverted; these tests are kept as a probe for a future corpus where near-dups reach top-8.")
class NearDupTest(Case):
    def test_case_and_whitespace_variant_collapses(self) -> None:
        self.put("p", "session", "sess-a", [(TODAY, "Zebracorn   Alpha\nbeta gamma")])
        self.put("p", "session", "sess-b", [(TODAY, "zebracorn alpha  BETA   gamma")])
        hits = self.find("zebracorn")
        self.assertEqual(len(hits), 1, [h.fragment for h in hits])

    def test_prefix_numbers_are_ignored(self) -> None:
        self.put("p", "session", "sess-a", [(TODAY, "12. zebracorn alpha beta gamma")])
        self.put("p", "session", "sess-b", [(TODAY, "zebracorn alpha beta gamma")])
        hits = self.find("zebracorn")
        self.assertEqual(len(hits), 1, [h.fragment for h in hits])

    def test_near_duplicate_collapses_and_keeps_memory_bank(self) -> None:
        # 101 words, one word differs at the end: 8-gram Jaccard = 93/95 ~= 0.979 (>= 0.9).
        base = "zebracorn " + " ".join("word%d" % i for i in range(99))
        self.put("p", "memory_bank", "notes/n.md", [(TODAY, base + " bank")])
        self.put("p", "session", "sess-a", [(TODAY, base + " chat")])
        hits = self.find("zebracorn")
        self.assertEqual(len(hits), 1, [h.fragment for h in hits])
        self.assertEqual(hits[0].source, "memory_bank")

    def test_near_duplicate_keeps_the_newer_session(self) -> None:
        base = "zebracorn " + " ".join("word%d" % i for i in range(99))
        self.put("p", "session", "new-sess", [(TODAY, base + " new")])
        self.put("p", "session", "old-sess", [(OLD, base + " old")])
        hits = self.find("zebracorn")
        self.assertEqual(len(hits), 1, [h.fragment for h in hits])
        self.assertEqual(hits[0].ref, "new-sess")

    def test_dissimilar_texts_do_not_collapse(self) -> None:
        shared = "zebracorn " + " ".join("alpha%d" % i for i in range(40))
        tail_a = " ".join("taila%d" % i for i in range(40))
        tail_b = " ".join("tailb%d" % i for i in range(40))
        self.put("p", "session", "sess-a", [(TODAY, shared + " " + tail_a)])
        self.put("p", "session", "sess-b", [(TODAY, shared + " " + tail_b)])
        hits = self.find("zebracorn")
        self.assertEqual(len(hits), 2, [h.fragment for h in hits])


class FakeEmbedder:
    """Deterministic stand-in: the query is e1, a fragment containing ``target`` embeds to e1, others to e2."""

    model_id = "fake"

    def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0] if "target" in text else [0.0, 1.0] for text in texts]


class RerankerTest(Case):
    def test_dense_reranker_scores_the_dense_relevant_fragment_higher(self) -> None:
        rerank = search_mod.dense_reranker(FakeEmbedder())
        scores = list(rerank("target query", ["irrelevant filler", "target fragment"]))
        self.assertEqual(len(scores), 2)
        self.assertGreater(scores[1], scores[0])
        self.assertEqual(scores, list(rerank("target query", ["irrelevant filler", "target fragment"])))

    def test_search_reranker_fixes_a_bm25_order(self) -> None:
        # BM25 (and so the fused order) favours raw repetition: the spam chunk says "zebracorn" four times.
        self.put("p", "session", "spam", [(TODAY, "zebracorn zebracorn zebracorn zebracorn filler filler")])
        self.put("p", "session", "good", [(TODAY, "target answer: zebracorn once")])
        self.assertEqual(self.find("zebracorn")[0].ref, "spam")
        hits = self.find("zebracorn", reranker=search_mod.dense_reranker(FakeEmbedder()))
        self.assertEqual(hits[0].ref, "good")


if __name__ == "__main__":
    sys.exit(unittest.main(verbosity=2))
