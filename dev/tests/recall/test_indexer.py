"""hermes-recall indexer (spec Task 4; REQ-001, REQ-003, REQ-013..015, REQ-022, REQ-023): a real store
in a temporary HERMES_HOME, real bank and wiki files, a stock state.db (rc_world.py); only the ONNX
session is fake (rc_embed_fakes.py)."""

import time

import pytest
from rc_embed_fakes import FakeSession, build_models_home
from rc_world import add_session, msg, tool_round, write


@pytest.fixture
def embedder(recall_home, monkeypatch):
    from hermes_recall import embedders

    build_models_home(recall_home, monkeypatch)
    return embedders.load("frida")


def _embedded():
    """Texts the fake ONNX session has embedded so far."""
    return sum(len(feed["input_ids"]) for feed in FakeSession.feeds)


def _refs(index, kind=None):
    sql = "SELECT kind, ref FROM sources" + (" WHERE kind = ?" if kind else "")
    return set(index.rows(sql, (kind,) if kind else ()))


def _chunk_ids(index, kind, ref):
    return [cid for (cid,) in index.rows(
        "SELECT c.id FROM chunks c JOIN sources s ON s.id = c.source_id WHERE s.kind = ? AND s.ref = ? "
        "ORDER BY c.id", (kind, ref))]


def _vectors(index, ids):
    marks = ",".join("?" * len(ids))
    return dict(index.rows("SELECT chunk_id, blob FROM vectors WHERE chunk_id IN (%s)" % marks, ids))


def test_turn_becomes_searchable_and_a_second_turn_keeps_the_first(recall_home):
    from hermes_recall.indexer import Indexer

    ix = Indexer(recall_home)
    ts = time.mktime((2026, 11, 20, 12, 0, 0, 0, 0, -1))
    try:
        queued = ix.index_turn("default", "s1", "shop", [
            {"role": "user", "text": "where is the quokka ledger?", "ts": ts},
            {"role": "tool", "text": "TOOL-OUTPUT listing", "ts": ts},
            {"role": "assistant", "text": "in billing/ledger.py", "ts": ts}])
        ix.index_turn("default", "s1", "shop", [{"role": "user", "text": "and the wombat report?", "ts": ts}])
        index = ix.index("default")

        assert queued == 2
        (hit,) = index.chunks(index.fts("quokka")).values()
        assert hit.header == "[session · chat · 2026-11-20 · project:shop]"
        assert hit.text == "User:\nwhere is the quokka ledger?\n\nAssistant:\nin billing/ledger.py"  # one passage
        assert (hit.kind, hit.ref, hit.scope, hit.project_id) == ("session", "s1", "project:shop", "shop")
        assert index.fts("wombat") and not index.fts("TOOL")
        assert len(_chunk_ids(index, "session", "s1")) == 2  # one per turn
    finally:
        ix.close()


def test_compaction_summary_is_part_of_its_session(recall_home):
    from hermes_recall.indexer import Indexer

    ix = Indexer(recall_home)
    try:
        ix.index_turn("default", "s1", "shop", [{"role": "user", "text": "hello", "ts": time.time()}])
        ix.index_summary("default", "s1", "## Goal\nplatypus reconciliation\n", "compaction")
        ix.index_summary("default", "s1", "session about the platypus job", "session_summary")
        index = ix.index("default")

        rows = index.chunks(index.fts("platypus")).values()
        assert {(r.kind, r.ref, r.scope) for r in rows} == {
            ("compaction", "s1", "project:shop"), ("session_summary", "s1", "project:shop")}
        with pytest.raises(ValueError):
            ix.index_summary("default", "s1", "x", "wiki")
    finally:
        ix.close()


def test_edited_bank_file_is_re_embedded_once_and_the_other_keeps_its_vectors(recall_home, embedder):
    from hermes_recall.indexer import Indexer

    edited = write(recall_home / ".memory-bank" / "a.md", "# A\nalpha beta\n")
    kept = write(recall_home / ".memory-bank" / "b.md", "# B\ngamma delta\n")
    ix = Indexer(recall_home, embedder=embedder)
    try:
        ix.reconcile("default")
        assert ix.embed_pending() == 2
        index = ix.index("default")
        kept_ids = _chunk_ids(index, "memory_bank", str(kept))
        kept_before = _vectors(index, kept_ids)
        before = _embedded()

        write(edited, "# A\n%s\n\n## More\nheron heron\n" % ("alpha otter " * 40))
        report = ix.reconcile("default")
        new_ids = _chunk_ids(index, "memory_bank", str(edited))
        ix.embed_pending()

        assert (report.indexed, report.unchanged) == (1, 1)
        assert _embedded() - before == len(new_ids) == 2
        assert _vectors(index, kept_ids) == kept_before
        assert index.model_id() == embedder.model_id
        assert ix.reconcile("default").indexed == 0 and ix.embed_pending() == 0
    finally:
        ix.close()


def test_deleted_and_renamed_files_leave_no_rows_under_the_old_ref(recall_home):
    from hermes_recall.indexer import Indexer

    gone = write(recall_home / ".memory-bank" / "gone.md", "# Gone\nkiwi\n")
    old = write(recall_home / ".memory-bank" / "old.md", "# Old\nmango\n")
    shared = write(recall_home / "llm-wiki" / "wiki" / "page.md", "# Page\nlychee\n")
    ix = Indexer(recall_home)
    try:
        ix.reconcile("default")
        assert ("wiki", str(shared)) in _refs(ix.index("shared-wiki"))
        gone.unlink()
        new = old.rename(old.with_name("new.md"))
        shared.unlink()

        report = ix.reconcile("default")
        index = ix.index("default")

        assert report.removed == 3
        assert _refs(index) == {("memory_bank", str(new))}
        assert _refs(ix.index("shared-wiki")) == set()
        assert not index.fts("kiwi") and index.fts("mango")
    finally:
        ix.close()


def test_delete_session_removes_turns_summary_compaction_and_vectors(recall_home, embedder):
    from hermes_recall.indexer import Indexer

    ix = Indexer(recall_home, embedder=embedder)
    try:
        for sid in ("s1", "s2"):
            ix.index_turn("default", sid, None, [{"role": "user", "text": "alpha " + sid, "ts": time.time()}])
            ix.index_summary("default", sid, "summary of " + sid, "session_summary")
            ix.index_summary("default", sid, "compaction of " + sid, "compaction")
        ix.embed_pending()
        index = ix.index("default")

        removed = ix.delete_session("default", "s1")

        assert removed == 3
        assert {ref for _, ref in _refs(index)} == {"s2"}
        assert index.rows("SELECT COUNT(*) FROM vectors WHERE chunk_id NOT IN (SELECT id FROM chunks)") == [(0,)]
        assert index.rows("SELECT COUNT(*) FROM vectors") == [(2,)]  # the turn and the summary
        assert not index.fts("s1") and index.fts("s2")
    finally:
        ix.close()


def test_catch_up_picks_up_a_session_that_ended_while_stopped(recall_home):
    from hermes_recall.indexer import Indexer

    add_session(recall_home, "early", [msg("user", "early quokka"), msg("assistant", "early reply")])
    first = Indexer(recall_home)
    try:
        report = first.catch_up()
        early_ids = _chunk_ids(first.index("default"), "session", "early")
    finally:
        first.close()
    assert report.sessions == 1 and len(early_ids) == 1
    time.sleep(0.01)
    add_session(recall_home, "late", tool_round("late wombat?", "late answer"), compaction="## Goal\nlate platypus\n")

    second = Indexer(recall_home)
    try:
        report = second.catch_up()
        index = second.index("default")

        assert report.sessions == 1
        assert _chunk_ids(index, "session", "early") == early_ids
        assert len(_chunk_ids(index, "session", "late")) == 1 and not index.fts("TOOL")
        assert _refs(index, "compaction") == {("compaction", "late")}
        assert second.last_reconcile("default") is not None
    finally:
        second.close()


def test_without_embedder_only_fts_rows_exist(recall_home):
    from hermes_recall.indexer import Indexer

    write(recall_home / ".memory-bank" / "a.md", "# A\nalpha\n")
    clock = iter([100.0, 200.0]).__next__
    ix = Indexer(recall_home, clock=clock)
    try:
        assert ix.last_reconcile("default") is None
        ix.reconcile("default")
        ix.index_turn("default", "s1", None, [{"role": "user", "text": "beta", "ts": 1.0}])
        index = ix.index("default")

        assert ix.embed_pending() == 0
        assert index.rows("SELECT COUNT(*) FROM vectors") == [(0,)]
        assert index.fts("alpha") and index.fts("beta")
        assert ix.last_reconcile("default") == 100.0
    finally:
        ix.close()

