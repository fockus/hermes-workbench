"""Stage 3 of plan rag-recall-quality: query-time dedup, recency boost, source/since filters.

Runs on the service runtime:

    HERMES_PYTHON_EXTRA_PATH=~/.local/share/hermes-recall/recall:~/.local/share/hermes-recall/deps \
      ~/.local/share/hermes-recall/scripts/hermes-python.sh recall/tests/test_search_stage3.py

The index holds one memory_bank note and one session in the profile index, one wiki page in
``shared-wiki``; no embedder, so only BM25 answers (fusion itself is covered by eval).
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
WEEK_AGO = time.strftime("%Y-%m-%d", time.localtime(time.time() - 7 * 86400))
MONTH_AGO = time.strftime("%Y-%m-%d", time.localtime(time.time() - 30 * 86400))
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


class DedupTest(Case):
    def test_identical_text_keeps_memory_bank_over_session(self) -> None:
        text = "zebracorn decision: the plan is accepted"
        self.put("p", "memory_bank", "plans/plan.md", [(TODAY, text)])
        self.put("p", "session", "sess-a", [(TODAY, text)])
        hits = self.find("zebracorn")
        self.assertEqual([h.fragment for h in hits], [text])
        self.assertEqual(hits[0].source, "memory_bank")

    def test_identical_text_keeps_wiki_over_session(self) -> None:
        text = "zebracorn runs on port 8765"
        self.put("shared-wiki", "wiki", "index.md", [(TODAY, text)])
        self.put("p", "session", "sess-a", [(TODAY, text)])
        hits = self.find("zebracorn")
        self.assertEqual([h.fragment for h in hits], [text])
        self.assertEqual(hits[0].source, "wiki")

    def test_identical_text_keeps_the_newer_session(self) -> None:
        text = "zebracorn was mentioned here"
        self.put("p", "session", "old-sess", [(OLD, text)])
        self.put("p", "session", "new-sess", [(TODAY, text)])
        hits = self.find("zebracorn")
        self.assertEqual([h.fragment for h in hits], [text])
        self.assertEqual(hits[0].ref, "new-sess")


class RecencyTest(Case):
    def test_newer_of_equal_relevance_ranks_first(self) -> None:
        self.put("p", "session", "old-session", [(MONTH_AGO, "zebracorn alpha beta gamma")])
        self.put("p", "session", "new-session", [(WEEK_AGO, "zebracorn gamma beta alpha")])
        hits = self.find("zebracorn")
        self.assertEqual([h.ref for h in hits], ["new-session", "old-session"])  # same terms, same length: BM25 ties
        self.assertGreater(hits[0].score, hits[1].score)


class FilterTest(Case):
    def setUp(self) -> None:
        super().setUp()
        self.put("p", "memory_bank", "plans/plan.md", [(TODAY, "zebracorn bank note")])
        self.put("p", "session", "sess-a", [(TODAY, "zebracorn chat line")])
        self.put("shared-wiki", "wiki", "index.md", [(TODAY, "zebracorn wiki page")])

    def test_source_filter_returns_only_that_source(self) -> None:
        for source, text in (("memory_bank", "zebracorn bank note"), ("session", "zebracorn chat line"),
                             ("wiki", "zebracorn wiki page")):
            hits = self.find("zebracorn", source=source)
            self.assertEqual([h.fragment for h in hits], [text], source)
            self.assertEqual({h.source for h in hits}, {source})

    def test_since_filter_drops_older_chunks(self) -> None:
        self.put("p", "session", "sess-b", [(OLD, "zebracorn old line")])
        self.assertEqual(len(self.find("zebracorn")), 4)  # every chunk matches
        hits = self.find("zebracorn", since=TODAY)
        self.assertNotIn("zebracorn old line", [h.fragment for h in hits])
        self.assertEqual(len(hits), 3)

    def test_since_filter_keeps_the_named_day(self) -> None:
        self.put("p", "session", "sess-b", [(TODAY, "zebracorn today line")])
        self.assertIn("zebracorn today line", [h.fragment for h in self.find("zebracorn", since=TODAY)])

    def test_unknown_source_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            self.find("zebracorn", source="email")

    def test_malformed_since_is_refused(self) -> None:
        for value in ("2026-13-45", "01.12.2026", "", "20261201"):
            with self.assertRaises(ValueError, msg=value):
                self.find("zebracorn", since=value)


if __name__ == "__main__":
    sys.exit(unittest.main(verbosity=2))
