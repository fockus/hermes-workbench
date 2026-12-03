"""hermes-recall index format/redaction mark (I-054 part 2): a new index is stamped, an index whose mark is
not current is refused (409 over HTTP, skipped by catch-up) until an operator rebuild. A real store,
indexer and loopback server in a temporary HERMES_HOME; only the embedder is fake."""

import pytest
from rc_search_corpus import FakeEmbedder
from rc_world import add_session, msg, wiki, write
from test_indexer_secrets import SECRET, work  # noqa: F401 - the ``work`` fixture: a profile with a stock secret source
from test_server import call, eventually, serve

SCOPE = {"kind": "general", "project_id": None}


def _meta(index):
    return dict(index.rows("SELECT key, value FROM index_meta WHERE key LIKE '%_version'"))


def _put(index, ref, text):
    from hermes_recall.chunker import Chunk
    from hermes_recall.store import Source

    index.put_source(Source("memory_bank", ref, "general", None, "m", "h", 0.0), [Chunk(0, "1-1", "[h]", text)]).result()


def _seed(home):
    """Indexed ``default`` (with the shared wiki) and ``work`` profiles, then closed."""
    from hermes_recall.indexer import Indexer

    write(home / ".memory-bank" / "notes" / "otter.md", "# Otter\nthe otter dam inspection\n")
    write(home / "profiles" / "work" / ".memory-bank" / "notes" / "heron.md", "# Heron\nthe heron release plan\n")
    wiki(home / "llm-wiki")
    write(home / "llm-wiki" / "wiki" / "glossary.md", "# Glossary\nshared terms\n")
    ix = Indexer(home)
    try:
        ix.reconcile("default")
        ix.reconcile("work")
    finally:
        ix.close()


def _age(home, name, key="redaction_version", value="0"):
    from hermes_recall.store import open_index

    index = open_index(home, name)
    try:
        index.submit(lambda conn: conn.execute("UPDATE index_meta SET value = ? WHERE key = ?", (value, key))).result()
    finally:
        index.close()


def _status(srv):
    return {entry["profile"]: entry for entry in call(srv, "GET", "/v1/status")[1]["indexes"]}


def _search(srv, profile, query):
    return call(srv, "POST", "/v1/search", {"profile": profile, "scope": SCOPE, "query": query})


# --- the mark ----------------------------------------------------------------------------------


def test_new_index_stamped_current(recall_home):
    from hermes_recall import index_version
    from hermes_recall.indexer import Indexer

    ix = Indexer(recall_home)
    try:
        index = ix.index("default")

        assert _meta(index) == {"format_version": str(index_version.FORMAT_VERSION),
                                "redaction_version": str(index_version.REDACTION_VERSION)}
        assert index_version.state(index) == "current" and not ix.is_outdated("default")
    finally:
        ix.close()


def test_index_with_data_no_mark_outdated(recall_home):
    from hermes_recall import index_version
    from hermes_recall.store import open_index

    index = open_index(recall_home, "default")  # opened below the indexer: nothing stamps it
    try:
        assert index_version.state(index) == "current"  # empty and unmarked: nothing to protect, stamped
        index.submit(lambda conn: conn.execute("DELETE FROM index_meta")).result()
        _put(index, "n.md", "leaked text")

        assert index_version.state(index) == "outdated" and _meta(index) == {}
    finally:
        index.close()


def test_older_redaction_mark_outdated(recall_home):
    from hermes_recall import index_version
    from hermes_recall.indexer import Indexer, IndexOutdated

    _seed(recall_home)
    _age(recall_home, "work")
    ix = Indexer(recall_home)
    try:
        with pytest.raises(IndexOutdated) as raised:
            ix.index("work")

        assert raised.value.profile == "work" and "index_version rebuild work" in raised.value.command
        assert index_version.state(ix.index("work", allow_outdated=True)) == "outdated"
        assert ix.index("default").rows("SELECT COUNT(*) FROM chunks") != [(0,)]
    finally:
        ix.close()


def test_newer_mark_outdated_not_downgraded(recall_home):
    from hermes_recall import index_version
    from hermes_recall.indexer import Indexer, IndexOutdated
    from hermes_recall.store import index_path

    _seed(recall_home)
    _age(recall_home, "work", "format_version", str(index_version.FORMAT_VERSION + 1))
    ix = Indexer(recall_home)
    try:
        with pytest.raises(IndexOutdated):  # a newer table layout is never opened, not even with allow_outdated
            ix.index("work", allow_outdated=True)

        assert ix.is_outdated("work") and index_version.verdict(index_path(recall_home, "work")) == "incompatible"
        assert dict(index_version._query(index_path(recall_home, "work"), "SELECT key, value FROM index_meta"))[
            "format_version"] == str(index_version.FORMAT_VERSION + 1)
    finally:
        ix.close()


# --- the service refuses -----------------------------------------------------------------------


def test_outdated_profile_is_refused_others_served_and_status_flags_it(recall_home):
    _seed(recall_home)
    _age(recall_home, "work")
    turn = {"profile": "work", "session_id": "s1", "project_id": None,
            "messages": [{"role": "user", "text": "a quokka turn", "ts": 1.0}]}
    with serve(recall_home, embedder=FakeEmbedder()) as srv:
        refused = _search(srv, "work", "heron release")
        before = _status(srv)["work"]["chunks"]
        writes = [call(srv, "POST", "/v1/index/turn", turn),
                  call(srv, "POST", "/v1/index/compaction", {"profile": "work", "session_id": "s1", "summary": "x"}),
                  call(srv, "POST", "/v1/index/session-end", {"profile": "work", "session_id": "s1", "summary": "x"}),
                  call(srv, "DELETE", "/v1/sessions/s1?profile=work")]
        served = eventually(lambda: [h for h in _search(srv, "default", "otter dam")[1].get("hits", []) if "otter" in h["fragment"]])
        status = _status(srv)

    assert refused[0] == 409 and refused[1]["error"] == "index_outdated" and refused[1]["profile"] == "work"
    assert "hermes_recall.index_version rebuild work --home" in refused[1]["rebuild"]
    assert [code for code, _ in writes] == [409] * 4 and all(b["error"] == "index_outdated" for _, b in writes)
    assert served and status["work"]["chunks"] == before > 0
    assert {name: e["outdated"] for name, e in status.items()} == {"default": False, "work": True, "shared-wiki": False}
    assert status["work"]["last_error"] == "index_outdated" and status["default"]["last_error"] is None


def test_outdated_shared_index_refuses_every_search(recall_home):
    _seed(recall_home)
    _age(recall_home, "shared-wiki", "format_version", "0")
    with serve(recall_home) as srv:
        answers = [_search(srv, name, "otter dam") for name in ("default", "work")]
        status = _status(srv)

    assert [(code, body["error"], body["profile"]) for code, body in answers] == [(409, "index_outdated", "shared-wiki")] * 2
    assert {name: e["outdated"] for name, e in status.items()} == {"default": False, "work": False, "shared-wiki": True}


def test_catch_up_skips_outdated_records_error_serves_others(recall_home):
    from hermes_recall.indexer import Indexer

    _seed(recall_home)
    _age(recall_home, "work")
    add_session(recall_home, "s1", [msg("user", "wombat question"), msg("assistant", "wombat answer")])
    add_session(recall_home / "profiles" / "work", "w1", [msg("user", "quokka question"), msg("assistant", "quokka answer")])
    ix = Indexer(recall_home)
    try:
        report = ix.catch_up()

        assert report.errors == {"work": "index_outdated"}
        assert ix.index("default").fts("wombat") and not ix.index("work", allow_outdated=True).fts("quokka")
        assert ix.embed_pending() == 0 and ix.is_outdated("work")
    finally:
        ix.close()


# --- the operator rebuild ----------------------------------------------------------------------


def test_rebuild_cli_outdated_index_current_and_redacted(recall_home, work, capsys):  # noqa: F811
    from hermes_recall import index_version
    from hermes_recall.store import index_path, open_index

    leaked = open_index(recall_home, "work")  # an index written before the redaction fix: no mark, a plain secret
    _put(leaked, "stale/old.md", "the token is %s here" % SECRET)
    leaked.close()
    assert SECRET.encode() in b"".join(p.read_bytes() for p in index_path(recall_home, "work").parent.glob("work.sqlite*"))
    home = str(recall_home)

    assert index_version.main(["list", "--home", home]) == 0
    listed = capsys.readouterr().out
    assert index_version.main(["rebuild", "work", "--home", home]) == 0

    index = open_index(recall_home, "work")
    try:
        assert "work outdated" in listed and index_version.state(index) == "current"
        assert index.rows("SELECT COUNT(*) FROM sources") == [(1,)]  # the note; the stale source is gone
        assert index.rows("SELECT COUNT(*) FROM chunks WHERE text LIKE ?", ("%the token is%",)) == [(1,)]
    finally:
        index.close()
    raw = b"".join(p.read_bytes() for p in index_path(recall_home, "work").parent.glob("work.sqlite*"))
    assert SECRET.encode() not in raw


def test_rebuild_cli_refuses_an_unknown_profile_and_touches_nothing(recall_home, capsys):
    from hermes_recall import index_version

    assert index_version.main(["rebuild", "nobody", "--home", str(recall_home)]) == 2
    assert "nobody" in capsys.readouterr().err and not (recall_home / "recall").exists()
