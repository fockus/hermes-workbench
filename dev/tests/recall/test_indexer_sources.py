"""hermes-recall indexer against what Hermes really stores (review round 1 of RC-IDX): secrets in
state.db and notes, sessions deleted or missed while the service was stopped, a summary before the first
turn, and read errors that must not prune. Real store, real files, stock state.db (rc_world.py)."""

import time

from rc_world import add_session, msg, world, write

SECRET = "sk-proj-abcdef1234567890abcdef1234567890XYZ"


def _refs(index):
    return set(index.rows("SELECT kind, ref FROM sources"))


def _chunk_ids(index, kind, ref):
    return [cid for (cid,) in index.rows(
        "SELECT c.id FROM chunks c JOIN sources s ON s.id = c.source_id WHERE s.kind = ? AND s.ref = ? "
        "ORDER BY c.id", (kind, ref))]


def _stored(index):
    return " ".join(t for (t,) in index.rows("SELECT text FROM chunks")) + " ".join(
        b for (b,) in index.rows("SELECT body FROM chunks_fts"))


def test_secrets_never_reach_the_chunks_even_with_redaction_off(recall_home, monkeypatch):
    import agent.redact
    from hermes_recall.indexer import Indexer

    monkeypatch.setattr(agent.redact, "_redact_enabled", lambda: False)  # security.redact_secrets: false
    write(recall_home / ".memory-bank" / "keys.md", "# Keys\nOPENAI_API_KEY=%s\n" % SECRET)
    add_session(recall_home, "s1", [msg("user", "my key is OPENAI_API_KEY=%s, keep it" % SECRET)],
                compaction="## Goal\nrotate %s\n" % SECRET)
    ix = Indexer(recall_home)
    try:
        ix.catch_up()
        ix.index_turn("default", "s2", None, [{"role": "user", "text": "live %s here" % SECRET, "ts": time.time()}])
        ix.index_summary("default", "s2", "summary %s" % SECRET, "session_summary")
        stored = _stored(ix.index("default"))

        assert "keep it" in stored and "rotate" in stored and "summary" in stored and "Keys" in stored
        assert SECRET not in stored and SECRET[8:30] not in stored
    finally:
        ix.close()


def test_catch_up_prunes_a_session_deleted_while_stopped_but_never_on_a_missing_state_db(recall_home):
    from hermes_recall.indexer import Indexer
    from hermes_state import SessionDB

    add_session(recall_home, "gone", [msg("user", "gone quokka")])
    add_session(recall_home, "kept", [msg("user", "kept wombat")])
    first = Indexer(recall_home)
    try:
        first.catch_up()
        first.index_summary("default", "gone", "gone summary", "session_summary")
    finally:
        first.close()
    db = SessionDB(db_path=recall_home / "state.db")
    try:
        assert db.delete_session("gone")
    finally:
        db.close()

    second = Indexer(recall_home)
    try:
        report = second.catch_up()
        index = second.index("default")
        assert report.pruned == 1 and {ref for _, ref in _refs(index)} == {"kept"}
        (recall_home / "state.db").rename(recall_home / "state.db.moved")
        assert second.catch_up().pruned == 0 and {ref for _, ref in _refs(index)} == {"kept"}
    finally:
        second.close()


def test_catch_up_loads_a_session_missed_live_though_older_than_an_indexed_one(recall_home):
    from hermes_recall import sources
    from hermes_recall.indexer import Indexer

    add_session(recall_home, "a", [msg("user", "alpha missed")])
    time.sleep(0.01)
    add_session(recall_home, "b", [msg("user", "beta live")])
    updated = {s.id: s.updated_at for s in sources.sessions(recall_home)}
    ix = Indexer(recall_home)
    try:
        ix.index_turn("default", "b", None, [{"role": "user", "text": "beta live", "ts": updated["b"]}])
        index = ix.index("default")
        b_ids = _chunk_ids(index, "session", "b")

        report = ix.catch_up()

        assert report.sessions == 1 and index.fts("alpha")
        assert _chunk_ids(index, "session", "b") == b_ids
    finally:
        ix.close()


def test_summary_before_the_first_turn_takes_the_project_from_state_db(recall_home):
    from hermes_recall.indexer import Indexer

    w = world(recall_home)
    add_session(recall_home, "s1", [], cwd=str(w.shop.folder / "src"), ended=False)
    ix = Indexer(recall_home)
    try:
        ix.index_summary("default", "s1", "early summary", "session_summary")

        assert ix.index("default").rows("SELECT scope, project_id FROM sources WHERE ref = 's1'") == [
            ("project:shop", "shop")]
    finally:
        ix.close()


def test_read_errors_are_not_deletions(recall_home):
    from hermes_recall.indexer import Indexer

    w = world(recall_home)
    ix = Indexer(recall_home)
    try:
        ix.reconcile("default")
        index = ix.index("default")
        before = _refs(index)
        w.general.chmod(0)
        try:
            assert ix.reconcile("default").removed == 0 and _refs(index) == before
        finally:
            w.general.chmod(0o644)
        write(recall_home / "projects.db", b"not a database" * 64)

        assert ix.reconcile("default").removed == 0 and _refs(index) == before
    finally:
        ix.close()


def test_catch_up_writes_no_session_while_projects_db_is_unreadable(recall_home):
    from hermes_recall.indexer import Indexer

    add_session(recall_home, "s1", [msg("user", "hello"), msg("assistant", "hi")])
    write(recall_home / "projects.db", b"not a database" * 64)
    ix = Indexer(recall_home)
    try:
        ix.catch_up()

        assert ("session", "s1") not in _refs(ix.index("default"))
    finally:
        ix.close()
