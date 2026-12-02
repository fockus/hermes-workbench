"""hermes-recall index integrity (I-054 review fixes): a stamp that fails is not cached, a downgraded index is
inspected read-only before any DDL, a rebuild touches only the requested index, builds beside the old one
and swaps after success, never destroys summaries silently, and one outdated index does not stop the
reconcile of the owner's others. Real store, indexer and loopback server in a temporary HERMES_HOME."""

import sqlite3

import pytest
from rc_world import add_session, msg, write
from test_index_version import _age, _meta, _seed, _search, _status
from test_server import serve


def _bytes(home, name):
    base = home / "recall" / ("%s.sqlite" % name)
    return b"".join(p.read_bytes() for p in (base, base.with_name(base.name + "-wal")) if p.exists())


def test_stamp_failure_is_not_cached_and_unmarked_writes_stay_refused(recall_home, monkeypatch):
    from hermes_recall import index_version
    from hermes_recall.indexer import Indexer

    def full_disk(index):
        raise OSError("disk full")

    ix = Indexer(recall_home)
    try:
        monkeypatch.setattr(index_version, "stamp", full_disk)
        for _ in range(2):  # the second call must not return a cached, unchecked index
            with pytest.raises(OSError):
                ix.index("default")
        monkeypatch.undo()

        assert _meta(ix.index("default")) == {"format_version": "1", "redaction_version": "1"}
    finally:
        ix.close()


def test_downgraded_index_is_not_touched_by_ddl_and_status_survives(recall_home):
    """A newer-format file keeps its own tables: no CREATE TABLE of ours, no MAX(updated_at) of ours."""
    profile = recall_home / "profiles" / "work"
    profile.mkdir(parents=True)
    path = recall_home / "recall" / "work.sqlite"
    path.parent.mkdir(parents=True)
    conn = sqlite3.connect(path)
    conn.executescript("CREATE TABLE index_meta(key TEXT PRIMARY KEY, value TEXT);"
                       "INSERT INTO index_meta VALUES ('format_version', '99'), ('redaction_version', '1');"
                       "CREATE TABLE sources(id INTEGER PRIMARY KEY, kind TEXT, ref TEXT);"
                       "INSERT INTO sources(kind, ref) VALUES ('doc', 'x');")
    conn.commit()
    conn.close()
    with serve(recall_home) as srv:
        status = _status(srv)["work"]
        refused = _search(srv, "work", "anything")

    conn = sqlite3.connect(path)
    tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    conn.close()
    assert tables == {"index_meta", "sources"}
    assert status["outdated"] is True and status["chunks"] is None and status["sources"] is None
    assert refused[0] == 409 and refused[1]["error"] == "index_outdated"


def test_rebuild_default_leaves_a_healthy_shared_wiki_alone(recall_home):
    from hermes_recall import index_version

    _seed(recall_home)
    _age(recall_home, "default")
    shared = _bytes(recall_home, "shared-wiki")
    ino = (recall_home / "recall" / "shared-wiki.sqlite").stat().st_ino

    assert index_version.main(["rebuild", "default", "--home", str(recall_home)]) == 0

    assert _bytes(recall_home, "shared-wiki") == shared
    assert (recall_home / "recall" / "shared-wiki.sqlite").stat().st_ino == ino


def test_rebuild_shared_wiki_leaves_default_sessions_alone(recall_home):
    from hermes_recall import index_version
    from hermes_recall.indexer import Indexer
    from hermes_recall.store import open_index

    _seed(recall_home)
    add_session(recall_home, "other", [msg("user", "a state.db session"), msg("assistant", "its answer")])
    ix = Indexer(recall_home)
    ix.index_turn("default", "live1", None, [{"role": "user", "text": "a turn state.db has not got yet", "ts": 1.0}])
    ix.close()
    _age(recall_home, "shared-wiki")
    default = _bytes(recall_home, "default")

    assert index_version.main(["rebuild", "shared-wiki", "--home", str(recall_home)]) == 0

    index = open_index(recall_home, "shared-wiki")
    try:
        assert index.rows("SELECT COUNT(*) FROM sources WHERE ref LIKE '%glossary.md'") == [(1,)]
        assert index_version.state(index) == "current"
    finally:
        index.close()
    assert _bytes(recall_home, "default") == default


@pytest.mark.parametrize("broken", ["projects.db", "state.db"])
def test_rebuild_incomplete_read_keeps_the_old_index_and_exits_nonzero(recall_home, capsys, broken):
    from hermes_recall import index_version

    _seed(recall_home)
    _age(recall_home, "default")
    old = _bytes(recall_home, "default")
    write(recall_home / broken, b"not a database" * 64)

    code = index_version.main(["rebuild", "default", "--home", str(recall_home)])

    assert code == 1 and "incomplete" in capsys.readouterr().err
    assert _bytes(recall_home, "default") == old  # the outdated index is still there, untouched
    assert not [p for p in (recall_home / "recall").iterdir() if p.name.startswith(".")]  # no build leftovers


def test_rebuild_with_accepted_session_summaries_refused_unless_dropped(recall_home, capsys):
    from hermes_recall import index_version
    from hermes_recall.indexer import Indexer
    from hermes_recall.store import open_index

    _seed(recall_home)
    ix = Indexer(recall_home)
    ix.index_summary("default", "s1", "weekly summary of the ferry project", "session_summary")
    ix.close()
    _age(recall_home, "default")
    old = _bytes(recall_home, "default")
    home = str(recall_home)

    assert index_version.main(["rebuild", "default", "--home", home]) == 2
    err = capsys.readouterr().err
    assert "session_summary" in err and "--drop-summaries" in err and _bytes(recall_home, "default") == old

    assert index_version.main(["rebuild", "default", "--home", home, "--drop-summaries"]) == 0
    index = open_index(recall_home, "default")
    try:
        assert index.rows("SELECT COUNT(*) FROM sources WHERE kind = 'session_summary'") == [(0,)]
        assert index_version.state(index) == "current"
    finally:
        index.close()


def test_reconcile_skips_outdated_default_but_reconciles_shared_wiki(recall_home):
    from hermes_recall.indexer import Indexer

    _seed(recall_home)
    _age(recall_home, "default")
    (recall_home / "llm-wiki" / "wiki" / "glossary.md").unlink()
    ix = Indexer(recall_home)
    try:
        report = ix.reconcile("default")

        assert report.errors == {"default": "index_outdated"} and report.removed == 1
        assert ix.index("shared-wiki").rows("SELECT COUNT(*) FROM sources WHERE ref LIKE '%glossary.md'") == [(0,)]
    finally:
        ix.close()


def test_catch_up_outdated_default_still_prunes_deleted_wiki_page_from_shared_index(recall_home):
    from hermes_recall.indexer import Indexer

    _seed(recall_home)
    _age(recall_home, "default")
    (recall_home / "llm-wiki" / "wiki" / "glossary.md").unlink()
    ix = Indexer(recall_home)
    try:
        report = ix.catch_up()

        assert report.errors == {"default": "index_outdated"}
        assert ix.index("shared-wiki").rows("SELECT COUNT(*) FROM sources WHERE ref LIKE '%glossary.md'") == [(0,)]
    finally:
        ix.close()


def test_search_from_another_profile_does_not_return_a_deleted_wiki_page_while_default_is_outdated(recall_home):
    _seed(recall_home)
    _age(recall_home, "default")
    (recall_home / "llm-wiki" / "wiki" / "glossary.md").unlink()
    with serve(recall_home) as srv:
        code, body = _search(srv, "work", "shared terms glossary")
        status = _status(srv)

    assert code == 200 and not [h for h in body["hits"] if "glossary" in h.get("ref", h.get("fragment", ""))]
    assert status["default"]["outdated"] is True and status["shared-wiki"]["sources"] == 1
