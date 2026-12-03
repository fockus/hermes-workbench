"""Reference source discovery and chunking (never the product): banks and wikis per the harness
conventions, Hermes projects from ``projects.db``, sessions from the stock ``state.db`` (read-only),
Markdown chunks with the ``[source · ref · date · scope]`` header, binary skip and the 2000-chunk cap."""

from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path

CAP = 2000
WORDS_PER_CHUNK = 300
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+\.md)\)|\[\[([^\]|#]+)")


def header(source: str, ref: str, ts: float, scope: str) -> str:
    return "[%s · %s · %s · %s]" % (source, ref, time.strftime("%Y-%m-%d", time.localtime(ts)), scope)


def scope_of(project_id: str | None) -> str:
    return "project:%s" % project_id if project_id else "general"


def chunk(text: str) -> list[tuple[str, str]]:
    """``(lines "a-b", body)`` blocks split at headings and every ~300 words."""
    out: list[tuple[str, str]] = []
    cur: list[str] = []
    start, words = 1, 0

    def flush(end: int) -> None:
        body = "\n".join(cur).strip()
        if body:
            out.append(("%d-%d" % (start, end), body))

    for n, line in enumerate(text.splitlines(), 1):
        if line.startswith("#") and words:
            flush(n - 1)
            cur, start, words = [], n, 0
        cur.append(line)
        words += len(line.split())
        if words >= WORDS_PER_CHUNK:
            flush(n)
            cur, start, words = [], n + 1, 0
    flush(start + len(cur) - 1)
    return out


def file_chunks(raw: bytes, cap: bool = True) -> tuple[list[tuple[str, str]], str | None]:
    if b"\x00" in raw:
        return [], "binary document skipped"
    blocks = chunk(raw.decode("utf-8", errors="replace"))
    if cap and len(blocks) > CAP:
        return blocks[:CAP], "capped at %d of %d chunks" % (CAP, len(blocks))
    return blocks, None


def projects(profile_home: Path) -> dict[str, list[str]]:
    """slug -> folders of the profile's Hermes projects (stock ``projects.db``)."""
    db = profile_home / "projects.db"
    if not db.exists():
        return {}
    conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        rows = conn.execute("SELECT p.slug, f.path FROM projects p JOIN project_folders f ON f.project_id = p.id "
                            "WHERE p.archived = 0").fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        conn.close()
    out: dict[str, list[str]] = {}
    for slug, folder in rows:
        out.setdefault(slug, []).append(folder)
    return out


def project_for(cwd: str | None, known: dict[str, list[str]]) -> str | None:
    best = None
    for slug, folders in known.items():
        for folder in folders:
            if cwd and (cwd == folder or cwd.startswith(folder.rstrip("/") + "/")):
                if best is None or len(folder) > len(best[1]):
                    best = (slug, folder)
    return best[0] if best else None


def _md(folder: Path, suffixes: tuple = (".md",)) -> list[Path]:
    return sorted(p for p in folder.rglob("*") if p.is_file() and p.suffix in suffixes) if folder.is_dir() else []


def _wiki(root: Path) -> list[Path]:
    """The pages under ``wiki/`` and the Markdown or text sources under ``raw/``."""
    return _md(root / "wiki") + _md(root / "raw", (".md", ".txt"))


def _project_banks(profile_home: Path, slug: str, folders: list[str]) -> list[Path]:
    """As the memory-bank plugin: the folder's own bank, else ``<profile home>/projects/<slug>/.memory-bank``."""
    own = [Path(f) / ".memory-bank" for f in folders if (Path(f) / ".memory-bank").is_dir()]
    return own or [profile_home / "projects" / slug / ".memory-bank"]


def file_sources(home: Path, profiles: dict[str, Path]) -> list[tuple[str, str, Path, str, str | None]]:
    """``(index, kind, path, scope, project_id)`` of every bank and wiki file."""
    out = []
    for name, ph in profiles.items():
        out += [(name, "memory_bank", p, "general", None) for p in _md(ph / ".memory-bank")]
        for slug, folders in projects(ph).items():
            for bank in _project_banks(ph, slug, folders):
                out += [(name, "memory_bank", p, scope_of(slug), slug) for p in _md(bank)]
            out += [(name, "wiki", p, scope_of(slug), slug) for p in _wiki(ph / "projects" / slug / "llm-wiki")]
    out += [("shared-wiki", "wiki", p, "wiki:shared", None) for p in _wiki(home / "llm-wiki")]
    return out


def sessions(profile_home: Path) -> list[tuple[str, str | None, list[tuple[str, str, float]], list[tuple[str, float]]]]:
    """``(session id, project, [(role, text, ts)] of user messages and final replies, [(summary, ts)])``."""
    db = profile_home / "state.db"
    if not db.exists():
        return []
    known = projects(profile_home)
    conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        out = []
        for sid, cwd in conn.execute("SELECT id, cwd FROM sessions").fetchall():
            turns, summaries = [], []
            for role, text, ts, calls, summary in conn.execute(
                    "SELECT role, content, timestamp, tool_calls, _compressed_summary FROM messages "
                    "WHERE session_id = ? ORDER BY id", (sid,)):
                if summary and text:
                    summaries.append((text, ts))
                elif role in ("user", "assistant") and text and not calls:
                    turns.append((role, text, ts))
            out.append((sid, project_for(cwd, known), turns, summaries))
        return out
    finally:
        conn.close()


def links(text: str) -> list[str]:
    """Names (``page-b.md``) of the wiki pages a chunk links to."""
    names = []
    for md, wiki in LINK.findall(text):
        name = Path(md or wiki.strip()).name
        names.append(name if name.endswith(".md") else name + ".md")
    return names
