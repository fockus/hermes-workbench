"""hermes-recall indexer freshness (spec Task 4 follow-ups b-d, folded into Task 6): a secret registered for
one profile is masked when that profile is indexed from another, ``/undo`` and compaction reach the index
at catch-up, and a read error never deletes. A stock state.db and real store in a temporary HERMES_HOME."""

import pytest
from rc_world import add_session, msg, write

SECRET = "zq8Hx7mPv2Lr9TwKc4Nd"  # opaque: no vendor prefix, so only the profile's registry knows it


def _texts(index, kind="session", ref="s1"):
    return [text for (text,) in index.rows(
        "SELECT c.text FROM chunks c JOIN sources s ON s.id = c.source_id WHERE s.kind = ? AND s.ref = ? "
        "ORDER BY c.ordinal", (kind, ref))]


def _db(profile_home):
    from hermes_state import SessionDB

    return SessionDB(db_path=profile_home / "state.db")


@pytest.fixture
def work_secret(recall_home):
    """Profile ``work`` gets its secret from a stock ``command`` secret source in its config.yaml, as the
    gateway's profile would; the indexer's process starts with nothing registered for it (a launchd start)."""
    from agent.redact_secret_sources import _VALUES_BY_HOME, publish_secret_source_values
    from hermes_cli.env_loader import reset_secret_source_cache
    from hermes_constants import hermes_home_key

    work = recall_home / "profiles" / "work"
    write(work / "config.yaml", "secrets:\n  command:\n    enabled: true\n"
          "    command: \"printf 'WORK_API_TOKEN=%s\\\\n'\"\n" % SECRET)
    reset_secret_source_cache(work)
    publish_secret_source_values(work, {})
    assert hermes_home_key(work) not in _VALUES_BY_HOME
    yield work
    reset_secret_source_cache(work)
    publish_secret_source_values(work, {})


def test_secret_registered_only_for_work_profile_is_masked_in_its_index(recall_home, work_secret):
    from hermes_recall.indexer import Indexer

    write(work_secret / ".memory-bank" / "notes" / "deploy.md", "# Deploy\nthe token is %s here\n" % SECRET)
    ix = Indexer(recall_home)
    try:
        ix.catch_up()
        index = ix.index("work")

        assert index.rows("SELECT COUNT(*) FROM chunks") != [(0,)]
        assert index.rows("SELECT COUNT(*) FROM chunks WHERE text LIKE ? OR header LIKE ?",
                          ("%" + SECRET + "%",) * 2) == [(0,)]
        assert index.rows("SELECT COUNT(*) FROM chunks_fts WHERE body LIKE ?", ("%" + SECRET + "%",)) == [(0,)]
        assert not index.fts(SECRET)
    finally:
        ix.close()


def test_undone_turn_is_unsearchable_after_catch_up(recall_home):
    from hermes_recall.indexer import Indexer

    add_session(recall_home, "s1", [msg("user", "alpha question"), msg("assistant", "alpha answer"),
                                    msg("user", "wombat question"), msg("assistant", "wombat answer")])
    add_session(recall_home, "s2", [msg("user", "lonely quokka"), msg("assistant", "lonely reply")])
    ix = Indexer(recall_home)
    try:
        ix.catch_up()
        index = ix.index("default")
        assert index.fts("wombat") and index.fts("quokka")
        db = _db(recall_home)
        try:
            db.rewind_user_turn("s1", -1)
            db.rewind_user_turn("s2", -1)
        finally:
            db.close()

        ix.catch_up()

        assert not index.fts("wombat") and index.fts("alpha")
        assert _texts(index) == ["alpha question", "alpha answer"]
        assert index.rows("SELECT COUNT(*) FROM sources WHERE kind = 'session' AND ref = 's2'") == [(0,)]
        assert not index.fts("quokka")
    finally:
        ix.close()


def test_unreadable_messages_never_drop_a_session(recall_home, monkeypatch):
    from hermes_recall import sources
    from hermes_recall.indexer import Indexer

    add_session(recall_home, "s1", [msg("user", "wombat question"), msg("assistant", "wombat answer")])
    ix = Indexer(recall_home)
    try:
        ix.catch_up()
        index = ix.index("default")
        db = _db(recall_home)
        try:
            db.rewind_user_turn("s1", -1)  # stale now, so catch-up reads its messages again
        finally:
            db.close()
        read = sources._read
        monkeypatch.setattr(sources, "_read", lambda db, sql, args=(): None if "m.session_id IN" in sql
                            else read(db, sql, args))

        ix.catch_up()

        assert _texts(index) == ["wombat question", "wombat answer"]
    finally:
        ix.close()


def test_compacted_session_indexes_each_message_once(recall_home):
    from hermes_recall import sources
    from hermes_recall.indexer import Indexer

    add_session(recall_home, "s1", [msg("user", "alpha question"), msg("assistant", "alpha answer"),
                                    msg("user", "wombat question"), msg("assistant", "wombat answer")])
    db = _db(recall_home)
    try:  # stock in-place compaction: originals archived (compacted=1), the kept turn carried as active copies
        carried = db.get_messages_as_conversation("s1")[2:]
        db.archive_and_compact("s1", [msg("user", "summary of the alpha turn")] + carried)
    finally:
        db.close()
    ix = Indexer(recall_home)
    try:
        (session,) = sources.sessions(recall_home)
        users = [text for role, text, _ in session.messages if role == "user"]

        ix.catch_up()

        assert users == ["alpha question", "wombat question", "summary of the alpha turn"]
        assert _texts(ix.index("default")).count("wombat question") == 1
    finally:
        ix.close()
