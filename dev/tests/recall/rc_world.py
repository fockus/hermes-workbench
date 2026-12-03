"""Fixture Hermes homes for the hermes-recall source and indexer tests: banks, wikis, a stock
``projects.db`` and a stock ``state.db``, both written through Hermes's own modules
(``hermes_cli.projects_db``, ``hermes_state.SessionDB``) so the schema is the installed one. Every path
is under the caller's temporary home; nothing here opens the real ~/.hermes."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace


def write(path: Path, text: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    return path


def wiki(root: Path) -> Path:
    write(root / "wiki" / "index.md", "# Wiki\n")
    (root / "raw").mkdir(parents=True, exist_ok=True)
    return root


def project(profile_home: Path, work: Path, slug: str, folder_bank: bool = True) -> SimpleNamespace:
    """A Hermes project ``slug`` in the profile's stock ``projects.db``, with its folder, bank and wiki."""
    from hermes_cli import projects_db

    folder = work / slug
    folder.mkdir(parents=True, exist_ok=True)
    bank = folder / ".memory-bank" if folder_bank else profile_home / "projects" / slug / ".memory-bank"
    bank.mkdir(parents=True, exist_ok=True)
    with projects_db.connect_closing(db_path=profile_home / "projects.db") as conn:
        projects_db.create_project(conn, name=slug, slug=slug, folders=[str(folder)])
    return SimpleNamespace(slug=slug, folder=folder, bank=bank, wiki=wiki(profile_home / "projects" / slug / "llm-wiki"))


def msg(role: str, content: str, **extra) -> dict:
    """One ``SessionDB.append_message`` call: ``tool_calls``, ``tool_call_id``, ``timestamp``, ..."""
    return dict(role=role, content=content, **extra)


TOOL_CALL = [{"id": "call_1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]


def tool_round(question: str, answer: str) -> list[dict]:
    """A user question, an intermediate assistant message with a tool call, the tool result, the final reply."""
    return [msg("user", question), msg("assistant", "let me look", tool_calls=TOOL_CALL),
            msg("tool", "TOOL-OUTPUT secret listing", tool_call_id="call_1", tool_name="terminal"),
            msg("assistant", answer)]


def add_session(profile_home: Path, session_id: str, messages: list[dict], *, cwd: str | None = None,
                compaction: str | None = None, ended: bool = True) -> None:
    """A session in the profile's stock ``state.db``; ``compaction`` is stored as Hermes stores a
    compaction summary (an assistant message with ``_compressed_summary``)."""
    from hermes_state import SessionDB

    db = SessionDB(db_path=profile_home / "state.db")
    try:
        db.create_session(session_id, "cli", cwd=cwd)
        for m in messages:
            db.append_message(session_id, **m)
        if compaction is not None:
            db.append_message(session_id, "assistant", compaction, _compressed_summary=True)
        if ended:
            db.end_session(session_id, "user_exit")
    finally:
        db.close()


def world(home: Path) -> SimpleNamespace:
    """The default profile with a general bank, a project with a folder bank (``shop``), one without
    (``blog``), a project wiki with ``wiki/`` and ``raw/`` files, and the shared wiki."""
    work = home.parent / "work"
    general = write(home / ".memory-bank" / "notes" / "general.md", "# General\nthe bot's own notes\n")
    shop = project(home, work, "shop")
    blog = project(home, work, "blog", folder_bank=False)
    shared = wiki(home / "llm-wiki")
    return SimpleNamespace(
        home=home, work=work, shop=shop, blog=blog, shared=shared,
        general=general,
        shop_bank=write(shop.bank / "progress.md", "# Progress\nshop checkout flow\n"),
        blog_bank=write(blog.bank / "plan.md", "# Plan\nblog drafts\n"),
        shop_page=write(shop.wiki / "wiki" / "pricing.md", "# Pricing\nshop tiers\n"),
        shop_raw_md=write(shop.wiki / "raw" / "imports" / "call.md", "call notes\n"),
        shop_raw_txt=write(shop.wiki / "raw" / "imports" / "log.txt", "plain text log\n"),
        shop_raw_pdf=write(shop.wiki / "raw" / "imports" / "doc.pdf", b"%PDF-1.4"),
        shared_page=write(shared / "wiki" / "glossary.md", "# Glossary\nshared terms\n"),
    )
