"""hermes-recall I-054 round-3 hardening: a config parse error never echoes secret values, an is_enabled-only
source must apply, concurrent first hydrations make one stock call, an unreadable header select or document
never lets a rebuild swap a partial index, an unmarked populated index is refused before any DDL, an unknown
schema needs --drop-summaries, the swap checkpoints the old WAL, concurrent rebuilds do not share a work
directory and the shared wiki rebuilds without projects.db. Real Indexer/store/server on a temporary home."""

import logging
import sqlite3
import threading
import time
import traceback

import pytest
from rc_world import add_session, msg, write
from test_index_integrity import _bytes
from test_index_version import _age, _search, _seed, _status
from test_indexer_secrets import _chunks, work  # noqa: F401 - ``work`` is a fixture
from test_indexer_secrets_strict import cleanup  # noqa: F401 - fixture
from test_server import serve

KEY_A, KEY_B = "kQ7xV2mLp9RtZ4wN8cHd", "uJ3bY6sFa1GeX5oM0iTv"


def _note(home):
    write(home / ".memory-bank" / "notes" / "n.md", "# N\nsome note about ferries\n")


def test_owner_scope_duplicate_yaml_key_error_does_not_echo_the_secret_values(recall_home, cleanup, caplog):  # noqa: F811
    from hermes_recall.indexer import Indexer
    from hermes_recall.indexer_reconcile import SecretsUnavailable
    from hermes_recall.server_engine import Engine

    home = recall_home / "profiles" / "work"
    cleanup(home)
    write(home / "config.yaml", "secrets:\n  command:\n    api_key: %s\n    api_key: %s\n" % (KEY_A, KEY_B))
    _note(home)
    ix = Indexer(recall_home)
    try:
        with pytest.raises(SecretsUnavailable) as raised:
            ix.reconcile("work")
        shown = repr(raised.value) + "".join(traceback.format_exception(raised.value))
    finally:
        ix.close()
    engine = Engine(recall_home)
    try:
        assert engine.ready.wait(10)
        status = repr(engine.status())
    finally:
        engine.close()

    assert "config.yaml" in shown and "work" in shown
    ours = "".join(logging.Formatter().format(r) for r in caplog.records if r.name.startswith("hermes_recall"))
    for text in (shown, status, ours):  # stock's own "cannot parse" warning is Hermes's, not ours
        assert KEY_A not in text and KEY_B not in text


def test_owner_scope_source_enabled_only_through_is_enabled_must_apply(recall_home, cleanup, monkeypatch):  # noqa: F811
    """A source whose ``is_enabled`` says yes with no ``enabled: true`` section (a vault_id) is still wanted."""
    from agent.secret_sources import registry
    from hermes_cli import env_loader
    from hermes_recall.indexer import Indexer
    from hermes_recall.indexer_reconcile import SecretsUnavailable

    home = recall_home / "profiles" / "work"
    cleanup(home)
    write(home / "config.yaml", "secrets:\n  vaultx:\n    vault_id: v1\n")
    _note(home)
    monkeypatch.setattr(registry, "enabled_source_names", lambda cfg, home_path: frozenset({"vaultx"}))
    monkeypatch.setattr(env_loader, "hydrate_profile_secret_sources", lambda h: {})  # fails open, marks nothing
    ix = Indexer(recall_home)
    try:
        with pytest.raises(SecretsUnavailable):
            ix.reconcile("work")

        assert _chunks(ix.index("work")) == 0 and not ix.hydrated
    finally:
        ix.close()


def test_owner_scope_concurrent_first_hydrations_make_one_stock_call(recall_home, work, monkeypatch):  # noqa: F811
    """One retry succeeds, the other would reset the mark and fail: with a lock the second just waits."""
    from hermes_cli import env_loader
    from hermes_recall.indexer import Indexer
    from hermes_recall.indexer_secrets import owner_scope

    real, calls, first_in, release = env_loader.hydrate_profile_secret_sources, [], threading.Event(), threading.Event()

    def hydrate(home):
        calls.append(str(home))
        if len(calls) > 1:
            raise RuntimeError("second hydration races the first")
        first_in.set()
        release.wait(5)
        return real(home)

    monkeypatch.setattr(env_loader, "hydrate_profile_secret_sources", hydrate)
    ix, failures = Indexer(recall_home), []

    def enter():
        try:
            with owner_scope(ix, "work"):
                pass
        except Exception as exc:  # noqa: BLE001
            failures.append(exc)

    try:
        first = threading.Thread(target=enter)
        first.start()
        assert first_in.wait(5)
        second = threading.Thread(target=enter)
        second.start()
        time.sleep(0.3)
        release.set()
        first.join(10)
        second.join(10)

        assert failures == [] and len(calls) == 1 and ix.hydrated == {str(work)}
    finally:
        ix.close()


def _break_header(home):
    """A state.db whose ``SELECT id`` works but the session header select (rewind_count) does not."""
    conn = sqlite3.connect(home / "state.db")
    conn.execute("ALTER TABLE sessions DROP COLUMN rewind_count")
    conn.commit()
    conn.close()


def test_catch_up_session_header_unreadable_is_an_error_and_rebuild_keeps_old_index(recall_home, capsys):
    from hermes_recall import index_version
    from hermes_recall.indexer import Indexer

    _seed(recall_home)
    add_session(recall_home, "s1", [msg("user", "a wombat question"), msg("assistant", "a wombat answer")])
    ix = Indexer(recall_home)
    try:
        ix.catch_up(only="default")
    finally:
        ix.close()
    _age(recall_home, "default")
    old = _bytes(recall_home, "default")
    _break_header(recall_home)

    code = index_version.main(["rebuild", "default", "--home", str(recall_home)])

    assert code == 1 and "incomplete" in capsys.readouterr().err
    assert _bytes(recall_home, "default") == old


def test_rebuild_unreadable_document_keeps_old_index_and_exits_nonzero(recall_home, capsys):
    from hermes_recall import index_version

    _seed(recall_home)
    _age(recall_home, "default")
    old = _bytes(recall_home, "default")
    note = recall_home / ".memory-bank" / "notes" / "otter.md"
    note.chmod(0)
    try:
        code = index_version.main(["rebuild", "default", "--home", str(recall_home)])
    finally:
        note.chmod(0o644)

    assert code == 1 and "unreadable" in capsys.readouterr().err
    assert _bytes(recall_home, "default") == old


def test_unmarked_populated_index_is_refused_before_any_ddl_and_status_survives(recall_home):
    profile = recall_home / "profiles" / "work"
    profile.mkdir(parents=True)
    path = recall_home / "recall" / "work.sqlite"
    path.parent.mkdir(parents=True)
    conn = sqlite3.connect(path)
    conn.executescript("CREATE TABLE sources(id INTEGER PRIMARY KEY, kind TEXT, ref TEXT);"
                       "INSERT INTO sources(kind, ref) VALUES ('doc', 'x');")
    conn.commit()
    conn.close()
    with serve(recall_home) as srv:
        status = _status(srv)["work"]
        refused = _search(srv, "work", "anything")

    conn = sqlite3.connect(path)
    tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    conn.close()
    assert tables == {"sources"}
    assert status["outdated"] is True and refused[0] == 409 and refused[1]["error"] == "index_outdated"


def test_rebuild_unknown_schema_refused_unless_summaries_are_dropped(recall_home, capsys):
    from hermes_recall import index_version

    _seed(recall_home)
    _age(recall_home, "default")
    conn = sqlite3.connect(recall_home / "recall" / "default.sqlite")
    conn.execute("ALTER TABLE sources RENAME TO sources_v0")  # a layout whose summaries we cannot count
    conn.commit()
    conn.close()
    old = _bytes(recall_home, "default")
    home = str(recall_home)

    assert index_version.main(["rebuild", "default", "--home", home]) == 2
    assert "--drop-summaries" in capsys.readouterr().err and _bytes(recall_home, "default") == old

    assert index_version.main(["rebuild", "default", "--home", home, "--drop-summaries"]) == 0


def test_swap_checkpoints_the_old_wal_before_removing_it(tmp_path, monkeypatch):
    """Interrupted between the unlink and the replace, the old file must still hold its committed rows."""
    from hermes_recall import index_version

    final, build = tmp_path / "recall" / "x.sqlite", tmp_path / "build"
    final.parent.mkdir()
    build.mkdir()
    (build / "x.sqlite").write_bytes(b"new")
    keep = sqlite3.connect(final)
    keep.execute("PRAGMA journal_mode=WAL")
    keep.execute("PRAGMA wal_autocheckpoint=0")
    keep.execute("CREATE TABLE t(v)")
    keep.execute("INSERT INTO t VALUES ('committed')")
    keep.commit()
    assert final.with_name("x.sqlite-wal").stat().st_size > 0

    def crash(src, dst):
        raise OSError("killed between unlink and replace")

    monkeypatch.setattr(index_version.os, "replace", crash)
    try:
        with pytest.raises(OSError):
            index_version._swap(build, final)
        main_only = tmp_path / "copy.sqlite"
        main_only.write_bytes(final.read_bytes())  # what survives when only the main file is left
        rows = sqlite3.connect(main_only).execute("SELECT v FROM t").fetchall()
    finally:
        keep.close()

    assert rows == [("committed",)]


def test_rebuild_does_not_touch_another_runs_work_directory(recall_home):
    from hermes_recall import index_version

    _seed(recall_home)
    _age(recall_home, "default")
    other = recall_home / "recall" / ".rebuild-default" / "default.sqlite"  # a concurrent run's half-built file
    write(other, b"half built")

    assert index_version.main(["rebuild", "default", "--home", str(recall_home)]) == 0

    assert other.read_bytes() == b"half built"
    assert not [p for p in (recall_home / "recall").iterdir() if p.name.startswith(".") and p != other.parent]


def test_rebuild_shared_wiki_needs_no_readable_projects_db(recall_home):
    from hermes_recall import index_version
    from hermes_recall.store import open_index

    _seed(recall_home)
    _age(recall_home, "shared-wiki")
    write(recall_home / "projects.db", b"not a database" * 64)

    assert index_version.main(["rebuild", "shared-wiki", "--home", str(recall_home)]) == 0

    index = open_index(recall_home, "shared-wiki")
    try:
        assert index.rows("SELECT COUNT(*) FROM sources WHERE ref LIKE '%glossary.md'") == [(1,)]
        assert index_version.state(index) == "current"
    finally:
        index.close()
