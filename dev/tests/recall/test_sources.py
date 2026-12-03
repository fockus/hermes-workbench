"""hermes-recall sources (spec Task 4, REQ-001): banks, wikis, Hermes projects and sessions of a
temporary Hermes home built by rc_world.py with the stock projects.db and state.db."""

import dataclasses
import sqlite3
import time

import pytest
from rc_world import add_session, msg, project, tool_round, world, write


def _by_path(docs):
    return {d.path: (d.kind, d.scope, d.project_id) for d in docs}


def test_documents_have_scope_and_kind_for_banks_and_wikis(recall_home):
    from hermes_recall import sources

    w = world(recall_home)

    found = _by_path(sources.documents(recall_home, "default"))

    assert found == {
        w.general: ("memory_bank", "general", None),
        w.shop_bank: ("memory_bank", "project:shop", "shop"),
        w.blog_bank: ("memory_bank", "project:blog", "blog"),
        w.shop.wiki / "wiki" / "index.md": ("wiki", "project:shop", "shop"),
        w.shop_page: ("wiki", "project:shop", "shop"),
        w.shop_raw_md: ("wiki", "project:shop", "shop"),
        w.shop_raw_txt: ("wiki", "project:shop", "shop"),
        w.blog.wiki / "wiki" / "index.md": ("wiki", "project:blog", "blog"),
        w.shared / "wiki" / "index.md": ("wiki", sources.SHARED, None),
        w.shared_page: ("wiki", sources.SHARED, None),
    }
    assert all(d.ref == str(d.path) for d in sources.documents(recall_home, "default"))


def test_named_profile_has_its_own_bank_and_no_shared_wiki(recall_home):
    from hermes_recall import sources

    world(recall_home)
    work_home = recall_home / "profiles" / "work"
    note = write(work_home / ".memory-bank" / "a.md", "# A\nwork profile\n")
    project(work_home, recall_home.parent / "work-w", "ops")

    assert sources.profiles(recall_home) == {"default": recall_home, "work": work_home}
    found = _by_path(sources.documents(recall_home, "work"))
    assert found[note] == ("memory_bank", "general", None)
    assert {scope for _, scope, _ in found.values()} == {"general", "project:ops"}


def test_symlink_leaving_its_root_is_skipped(recall_home, tmp_path):
    from hermes_recall import sources

    w = world(recall_home)
    outside = write(tmp_path / "outside" / "secret.md", "# outside\n")
    (recall_home / ".memory-bank" / "link.md").symlink_to(outside)
    (w.shop.wiki / "wiki" / "link.md").symlink_to(outside)

    paths = {d.path.name for d in sources.documents(recall_home, "default")}

    assert "link.md" not in paths and "general.md" in paths


def test_projects_reads_stock_projects_db(recall_home):
    from hermes_recall import sources

    w = world(recall_home)

    assert sources.projects(recall_home) == {"shop": [str(w.shop.folder)], "blog": [str(w.blog.folder)]}


def test_missing_projects_db_and_state_db_give_empty_lists(recall_home):
    from hermes_recall import sources

    write(recall_home / ".memory-bank" / "a.md", "# A\n")

    assert sources.projects(recall_home) == {}
    assert sources.sessions(recall_home) == []
    assert [d.scope for d in sources.documents(recall_home, "default")] == ["general"]
    assert sources.documents(recall_home / "missing", "default") == []


def test_sessions_return_user_messages_and_final_replies_only(recall_home):
    from hermes_recall import sources

    w = world(recall_home)
    add_session(recall_home, "s1", tool_round("where is the quokka ledger?", "in billing/ledger.py"),
                cwd=str(w.shop.folder / "src"), compaction="## Goal\nquokka migration\n")

    (session,) = sources.sessions(recall_home)

    assert session.id == "s1" and session.project_id == "shop"
    assert [(role, text) for role, text, _ in session.messages] == [
        ("user", "where is the quokka ledger?"), ("assistant", "in billing/ledger.py")]
    assert [text for text, _ in session.compactions] == ["## Goal\nquokka migration\n"]
    assert session.updated_at >= max(ts for _, _, ts in session.messages)


def test_sessions_load_only_ids_without_a_mark_or_updated_after_it(recall_home):
    from hermes_recall import sources

    add_session(recall_home, "old", [msg("user", "first")])
    time.sleep(0.01)
    add_session(recall_home, "new", [msg("user", "second")])
    updated = {s.id: s.updated_at for s in sources.sessions(recall_home)}

    assert [s.id for s in sources.sessions(recall_home, marks={"old": updated["old"]})] == ["new"]
    assert [s.id for s in sources.sessions(recall_home, marks={"old": updated["old"] - 1, "new": updated["new"]})] == ["old"]
    assert sorted(updated) == ["new", "old"]


def test_scope_label_scope_and_machine():
    from hermes_recall import sources

    scope = sources.Scope(profile="default", kind="project", project_id="shop", machine=sources.machine())

    assert sources.scope_label("shop") == "project:shop" and sources.scope_label(None) == "general"
    assert sources.machine() and sources.machine() == scope.machine
    with pytest.raises(dataclasses.FrozenInstanceError):
        scope.kind = "general"


def test_undone_turns_and_codex_interim_replies_are_not_returned(recall_home):
    from hermes_recall import sources
    from hermes_state import SessionDB

    add_session(recall_home, "s1", [msg("user", "kept question"), msg("user", "undone question"),
                                    msg("assistant", "interim note", finish_reason="incomplete"),
                                    msg("assistant", "draft to verify", finish_reason="verification_required"),
                                    msg("assistant", "hook continue draft", finish_reason="verify_hook_continue"),
                                    msg("assistant", "final answer", finish_reason="stop")])
    with sqlite3.connect(recall_home / "state.db") as conn:
        ((row_id,),) = conn.execute("SELECT id FROM messages WHERE content = 'undone question'").fetchall()
    db = SessionDB(db_path=recall_home / "state.db")
    try:
        assert db.deactivate_message("s1", row_id) == 1  # what /undo leaves: active = 0, compacted = 0
    finally:
        db.close()

    (session,) = sources.sessions(recall_home)

    assert [(role, text) for role, text, _ in session.messages] == [("user", "kept question"), ("assistant", "final answer")]


def test_multi_part_user_message_keeps_its_text(recall_home):
    from hermes_recall import sources

    parts = [{"type": "text", "text": "caption"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]
    add_session(recall_home, "s1", [msg("user", parts), msg("assistant", "nice picture")])

    (session,) = sources.sessions(recall_home)

    assert [text for _, text, _ in session.messages] == ["caption", "nice picture"]


def test_project_without_folders_keeps_its_bank(recall_home):
    from hermes_cli import projects_db
    from hermes_recall import sources

    with projects_db.connect_closing(db_path=recall_home / "projects.db") as conn:
        projects_db.create_project(conn, name="solo", slug="solo")
    note = write(recall_home / "projects" / "solo" / ".memory-bank" / "note.md", "# Note\nsolo plan\n")

    assert sources.projects(recall_home) == {"solo": []}
    assert _by_path(sources.documents(recall_home, "default"))[note] == ("memory_bank", "project:solo", "solo")


def test_unreadable_databases_give_none_not_an_empty_world(recall_home):
    from hermes_recall import sources

    assert sources.session_ids(recall_home) is None  # no state.db: unknown, not "no sessions"
    add_session(recall_home, "s1", [msg("user", "hello")])
    assert sources.session_ids(recall_home) == {"s1"}
    write(recall_home / "projects.db", b"not a database" * 64)

    assert sources.projects(recall_home) is None and sources.documents(recall_home, "default") is None
    assert sources.sessions(recall_home) == []  # scopes unknown: nothing to index until projects.db reads
    write(recall_home / "state.db", b"not a database" * 64)
    assert sources.session_ids(recall_home) is None
