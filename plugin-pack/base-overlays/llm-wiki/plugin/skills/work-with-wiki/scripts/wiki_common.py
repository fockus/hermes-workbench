"""Shared primitives for structural LLM Wiki search (stdlib only).

Mirrors the runtime's corpus rules (``scripts/llm_wiki/config.py`` and
``documents.py``) without importing it: same ``include``/``exclude``
semantics, hidden directories and symlinks refused, ``.index/`` never read.
Frontmatter is parsed as a YAML *subset* (scalars, ``- item`` lists, inline
``[a, b]`` lists, ``|``/``>`` block scalars) so no PyYAML is required.
"""

import fnmatch
import json
import os
import re
from pathlib import Path, PurePosixPath

SKIP_DIRS = {"node_modules", "__pycache__", ".venv", ".git", ".index"}
DEFAULTS = {"include": ["wiki", "raw"], "exclude": []}
MAX_SCAN_BYTES = 5_000_000

HEADING = re.compile(r"^(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
FENCE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
WIKILINK = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
MDLINK = re.compile(r"(?<!!)\[([^\]]*)\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
URL = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://|^mailto:|^#")


class WikiError(Exception):
    """Usage or environment problem; callers map it to exit code 2."""


# --- root and corpus -------------------------------------------------------


def wiki_root(value=None):
    """``--root`` wins, then ``$MB_WIKI``, then the general Wiki in the profile home."""
    raw = value or os.environ.get("MB_WIKI") or "~/.hermes/llm-wiki"
    path = Path(raw).expanduser()
    if not path.is_dir():
        raise WikiError(f"wiki root not found: {path}")
    return path.resolve()


def load_config(root):
    path = root / ".wiki.json"
    cfg = dict(DEFAULTS)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise WikiError(f"invalid .wiki.json: {exc}") from None
        if isinstance(data, dict):
            for key in ("include", "exclude"):
                if isinstance(data.get(key), list):
                    cfg[key] = [p for p in data[key] if isinstance(p, str) and p]
            if isinstance(data.get("max_file_bytes"), int):
                cfg["max_file_bytes"] = data["max_file_bytes"]
    return cfg


def excluded(rel, cfg):
    """Same matching as ``documents.permitted``: exact prefix or fnmatch."""
    return any(
        rel == pat or rel.startswith(pat.rstrip("/") + "/") or fnmatch.fnmatch(rel, pat)
        for pat in cfg["exclude"]
    )


def permitted(rel, cfg):
    path = PurePosixPath(rel)
    if path.is_absolute() or ".." in path.parts:
        return False
    if any(part.startswith(".") for part in path.parts):
        return False
    if any(part in SKIP_DIRS for part in path.parts):
        return False
    if not any(rel == p or rel.startswith(p.rstrip("/") + "/") for p in cfg["include"]):
        return False
    return not excluded(rel, cfg)


def _has_symlink(root, rel):
    parts = PurePosixPath(rel).parts
    return any((root / Path(*parts[:i])).is_symlink() for i in range(1, len(parts) + 1))


def markdown_files(root, cfg, prefix="wiki"):
    """Relative POSIX paths of ``*.md`` under one include prefix, sorted."""
    base = root / prefix
    if not base.exists() or base.is_symlink():
        return []
    found = []
    for path in sorted(base.rglob("*.md")):
        rel = path.relative_to(root).as_posix()
        if not path.is_file() or _has_symlink(root, rel) or not permitted(rel, cfg):
            continue
        if path.stat().st_size > cfg.get("max_file_bytes", MAX_SCAN_BYTES):
            continue
        found.append(rel)
    return found


# --- frontmatter -----------------------------------------------------------


def _scalar(raw):
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1].strip()
    return value


def _inline_list(raw):
    inner = raw.strip()[1:-1].strip()
    if not inner:
        return []
    return [_scalar(item) for item in inner.split(",") if item.strip()]


def parse_frontmatter(lines, limit=200):
    """``(meta, key_lines, offset)``; meta values are ``str`` or ``list[str]``."""
    meta, key_lines = {}, {}
    if not lines or lines[0].strip() != "---":
        return meta, key_lines, 0
    close = None
    for i, line in enumerate(lines[1:limit], 1):
        if line.strip() in {"---", "..."}:
            close = i
            break
    if close is None:
        return meta, key_lines, 0
    key = None
    i = 1
    while i < close:
        line = lines[i]
        stripped = line.strip()
        i += 1
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 0:
            match = re.match(r"^([A-Za-z0-9_.-]+)\s*:\s*(.*)$", line)
            if not match:
                key = None
                continue
            key, raw = match.group(1), match.group(2)
            key_lines[key] = i  # 1-based line of the key
            if raw.strip() in {"|", ">", "|-", ">-", "|+", ">+"}:
                block = []
                while i < close and (not lines[i].strip() or lines[i][:1] in " \t"):
                    block.append(lines[i].strip())
                    i += 1
                meta[key] = " ".join(part for part in block if part)
            elif raw.strip().startswith("[") and raw.strip().endswith("]"):
                meta[key] = _inline_list(raw)
            elif raw.strip():
                meta[key] = _scalar(raw)
            else:
                items = []
                while i < close:
                    probe = lines[i]
                    if probe.strip().startswith("- ") or probe.strip() == "-":
                        items.append(_scalar(probe.strip()[1:] if probe.strip() != "-" else ""))
                        i += 1
                    elif probe.strip() and len(probe) - len(probe.lstrip()) >= 2:
                        if items:
                            items[-1] = f"{items[-1]} {probe.strip()}".strip()
                        i += 1
                    else:
                        break
                meta[key] = items if items else ""
        elif key and indent >= 2 and stripped.startswith("- "):
            items = meta.get(key)
            if not isinstance(items, list):
                items = [] if not items else [items]
            items.append(_scalar(stripped[2:]))
            meta[key] = items
        # nested mappings are kept out of meta: only scalars and lists are searchable
    return meta, key_lines, close + 1


def field_values(meta, name):
    """All values for one key as a flat list of strings."""
    value = meta.get(name)
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value]
    return [str(value)] if str(value) else []


def tags_of(meta):
    names = []
    for item in field_values(meta, "tags"):
        for part in re.split(r"[,\s]+", item):
            part = part.strip()
            if part:
                names.append(part)
    return names


# --- markdown structure ----------------------------------------------------


def headings(lines, offset=0):
    """ATX headings outside fenced code blocks: dicts with 1-based ``line``."""
    found = []
    fence = None
    for number, line in enumerate(lines, 1):
        if number <= offset:
            continue
        match = FENCE.match(line)
        if match:
            marker = match.group(1)[0]
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
            continue
        if fence is not None:
            continue
        hit = HEADING.match(line)
        if hit:
            title = hit.group(2).strip()
            found.append({"line": number, "level": len(hit.group(1)), "title": title})
    return found


def links(lines, offset=0):
    """Wiki-links and inline markdown links outside fenced code blocks."""
    found = []
    fence = None
    for number, line in enumerate(lines, 1):
        if number <= offset:
            continue
        match = FENCE.match(line)
        if match:
            marker = match.group(1)[0]
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
            continue
        if fence is not None:
            continue
        for hit in WIKILINK.finditer(line):
            found.append(
                {
                    "line": number,
                    "kind": "wikilink",
                    "target": hit.group(1).strip(),
                    "text": (hit.group(2) or hit.group(1)).strip(),
                }
            )
        for hit in MDLINK.finditer(line):
            found.append(
                {
                    "line": number,
                    "kind": "link",
                    "target": hit.group(2).strip(),
                    "text": hit.group(1).strip(),
                }
            )
    return found


def slug(text):
    return re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-")


def title_of(meta, pages_headings, rel):
    for key in ("title",):
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    first = next((h["title"] for h in pages_headings if h["level"] == 1), "")
    return first or Path(rel).stem


def page_keys(rel, title):
    """Every spelling a link may use to point at this page, lowercased."""
    stem = Path(rel).stem
    keys = {rel.lower(), rel[:-3].lower() if rel.endswith(".md") else rel.lower(),
            stem.lower(), title.lower(), slug(title)}
    return {key for key in keys if key}


def normalize_target(target, source_rel):
    """Lowercased comparison key(s) for one link target."""
    raw = target.strip()
    base = raw.split("#", 1)[0].strip()
    if not base:
        return set()
    keys = {base.lower(), base[:-3].lower() if base.lower().endswith(".md") else base.lower()}
    resolved = PurePosixPath(source_rel).parent / base
    parts = []
    for part in resolved.parts:
        if part == "..":
            if parts:
                parts.pop()
        elif part != ".":
            parts.append(part)
    path = PurePosixPath(*parts).as_posix()
    keys.add(path.lower())
    if path.lower().endswith(".md"):
        keys.add(path[:-3].lower())
    return {key for key in keys if key}


# --- corpus load -----------------------------------------------------------


def load_pages(root, cfg, prefix="wiki"):
    """Parse every permitted page once; returns a list of page dicts."""
    pages = []
    for rel in markdown_files(root, cfg, prefix):
        try:
            text = (root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = text.splitlines()
        meta, key_lines, offset = parse_frontmatter(lines)
        page_headings = headings(lines, offset)
        title = title_of(meta, page_headings, rel)
        pages.append(
            {
                "path": rel,
                "title": title,
                "meta": meta,
                "key_lines": key_lines,
                "offset": offset,
                "lines": lines,
                "text": text,
                "headings": page_headings,
                "links": links(lines, offset),
                "keys": page_keys(rel, title),
            }
        )
    return pages


def resolve_page(pages, query):
    """Find one page by path, stem, title or slug (case-insensitive)."""
    needle = query.strip().lower()
    if not needle:
        raise WikiError("empty page name")
    needle = needle[len("wiki/"):] if needle.startswith("wiki/") else needle
    variants = {needle, needle[:-3] if needle.endswith(".md") else needle}
    for page in pages:
        if page["keys"] & variants:
            return page
    slugified = slug(needle)
    for page in pages:
        if slugified and slugified in page["keys"]:
            return page
    raise WikiError(f"page not found: {query}")


def parse_int(value, name, low=0, high=20):
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise WikiError(f"{name} expects an integer") from None
    if not low <= number <= high:
        raise WikiError(f"{name} must be between {low} and {high}")
    return number
