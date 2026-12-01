#!/usr/bin/env python3
"""Curate the LLM Wiki from today's distilled Memory Bank knowledge.

Default mode is PROPOSE: nothing under wiki/ is touched; drafts go to
<root>/.proposed/. --apply promotes drafts with snapshot rollback on lint errors.
--consolidate audits duplicates/orphans/broken links (report unless --apply).

Layer 1 contract (``scripts/capture.py``, see ``references/capture.md``): the
queue is ``<root>/.inbox/*.json`` and every ``artifacts[].path`` is relative to
the Wiki root (``raw/artifacts/<date>/<stem>-<sha8><ext>``); absolute paths are
accepted while they resolve inside the root. Artifacts are read as bounded
excerpts (4 KB each, 8 KB per record) so the record itself is never rejected.

Stdlib only.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

DEFAULT_ROOT = Path.home() / ".hermes" / "llm-wiki"
DEFAULT_BANK = Path.home() / ".hermes" / ".memory-bank"
DEFAULT_SKILLS = Path.home() / ".hermes" / "skills"
_PLUGIN_CLI = Path(__file__).resolve().parents[5] / "scripts" / "wiki.py"
DEFAULT_CLI = _PLUGIN_CLI if _PLUGIN_CLI.is_file() else Path(
    "/home/fockus/.local/share/hermes-mac-plugins/skill-llm-wiki/scripts/wiki.py"
)
DEFAULT_MODEL = "deepseek-v4.1-flash"
PAYLOAD_LIMIT = 30_000
MAX_PAGES = 6
QUEUE_SCHEMA = "wiki-capture/v1"
CAPTURE_MAX_BYTES = 131_072
# Per-artifact excerpt caps. The record is never rejected for a big artifact:
# capture admits artifacts up to 5 MB, so the curator reads a bounded prefix.
ARTIFACT_MAX_BYTES = 4_096
ARTIFACT_TOTAL_BYTES = 8_192
TEXT_SUFFIXES = {
    ".md", ".markdown", ".txt", ".json", ".yaml", ".yml", ".toml", ".ini",
    ".cfg", ".conf", ".py", ".sh", ".bash", ".js", ".ts", ".html", ".css",
    ".sql", ".xml", ".csv", ".log", ".diff", ".patch",
}
CHANGELOG_RE = re.compile(r"<!--\s*changelog:", re.I)


# ---------------------------------------------------------------- basics


def eprint(*a) -> None:
    print(*a, file=sys.stderr)


def local_today() -> str:
    return datetime.now().astimezone().date().isoformat()


def read_text(path: Path, limit: int | None = None) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if limit and len(text) > limit:
        return text[:limit] + "\n… [обрезано]"
    return text


def parse_frontmatter(text: str) -> tuple[dict, str]:
    """Minimal YAML-ish frontmatter: scalars and '-' lists. Returns (meta, body)."""
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end == -1:
        return {}, text
    raw = text[3:end].strip("\n")
    body = text[end + 4 :].lstrip("\n")
    meta: dict = {}
    key = None
    for line in raw.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if re.match(r"^\s+-\s+", line) and key:
            meta.setdefault(key, [])
            if not isinstance(meta[key], list):
                meta[key] = []
            meta[key].append(line.split("-", 1)[1].strip().strip("'\""))
            continue
        m = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if m:
            key, val = m.group(1), m.group(2).strip()
            if val.startswith("[") and val.endswith("]"):
                meta[key] = [
                    x.strip().strip("'\"") for x in val[1:-1].split(",") if x.strip()
                ]
            elif val:
                meta[key] = val.strip("'\"")
            else:
                meta[key] = []
    return meta, body


def render_page(meta: dict, body: str) -> str:
    lines = ["---"]
    for key in ("type", "status", "updated"):
        lines.append(f"{key}: {meta.get(key, '')}")
    src = meta.get("sources") or []
    if isinstance(src, str):
        src = [src]
    lines.append("sources:")
    for s in src:
        lines.append(f"  - {s}")
    lines.append("---")
    return "\n".join(lines) + "\n\n" + body.strip() + "\n"


def page_title(text: str, fallback: str) -> str:
    for line in text.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return fallback


TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def slugify(value: str, fallback: str = "page") -> str:
    value = (value or "").strip().lower()
    value = "".join(TRANSLIT.get(ch, ch) for ch in value)
    value = re.sub(r"[^a-z0-9]+", "-", value).strip("-")
    value = re.sub(r"-{2,}", "-", value)[:64].strip("-")
    return value or fallback


def normalize_link_target(value: str) -> str:
    return re.sub(r"[\s_\-]+", "", value.lower().replace(".md", ""))


def truncate_line(text: str, width: int = 850) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= width else text[: width - 1].rstrip() + "…"


# ---------------------------------------------------------------- inputs


def progress_sections(path: Path, day: str) -> list[tuple[str, str]]:
    text = read_text(path)
    if not text:
        return []
    blocks: list[tuple[str, str]] = []
    cur_head, cur = "", []
    for line in text.splitlines():
        if line.startswith("## "):
            if cur_head and day in cur_head:
                blocks.append((cur_head[3:].strip(), "\n".join(cur).strip()))
            cur_head, cur = line, []
        else:
            cur.append(line)
    if cur_head and day in cur_head:
        blocks.append((cur_head[3:].strip(), "\n".join(cur).strip()))
    return [(h, b) for h, b in blocks if b]


def extract_description(path: Path) -> str:
    text = read_text(path, 8000)
    meta, body = parse_frontmatter(text)
    desc = meta.get("description")
    if isinstance(desc, str) and desc.strip():
        return desc.strip().strip('"')[:300]
    for line in body.splitlines():
        line = line.strip()
        if line and not line.startswith(("#", "```", "<!--", "|")):
            return line[:300]
    return ""


def _as_list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _clip(value, limit: int) -> str:
    text = str(value or "").replace("\r\n", "\n").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def read_capture(path: Path, root: Path, day: str) -> tuple[dict | None, str]:
    """Validate one capture JSON and render it as compact curator input."""
    try:
        size = path.stat().st_size
    except OSError as exc:
        return None, f"{path.name}: {exc}"
    if size > CAPTURE_MAX_BYTES:
        return None, f"{path.name}: превышен лимит {CAPTURE_MAX_BYTES} B"
    try:
        cap = json.loads(read_text(path))
    except json.JSONDecodeError as exc:
        return None, f"{path.name}: невалидный JSON ({exc})"
    if not isinstance(cap, dict):
        return None, f"{path.name}: ожидался объект"
    schema = str(cap.get("schema") or "")
    if schema and schema != QUEUE_SCHEMA:
        return None, f"{path.name}: schema={schema}, ожидался {QUEUE_SCHEMA}"
    created = str(cap.get("created_at") or "")
    if not created:
        try:
            created = datetime.fromtimestamp(path.stat().st_mtime).isoformat()
        except OSError:
            created = ""
    if day and not created.startswith(day):
        return None, ""  # not today's capture; silently skipped

    task = cap.get("task") or {}
    if isinstance(task, str):
        task = {"summary": task}
    elif not isinstance(task, dict):
        task = {}
    lines = [
        f"capture_id: {cap.get('id') or path.stem}",
        f"created_at: {created}",
        f"session_id: {_clip(cap.get('session_id'), 120)}",
        f"task: {_clip(task.get('summary') or task.get('goal'), 2000)}",
        f"status: {_clip(task.get('status') or cap.get('status'), 40)}",
    ]
    files = _as_list(cap.get("files_touched"))[:50]
    if files:
        lines.append("files_touched:")
        for f in files:
            if isinstance(f, dict):
                lines.append(
                    f"- {_clip(f.get('path'), 300)} [{_clip(f.get('action'), 20)}, "
                    f"{f.get('bytes', '?')} B]"
                )
            else:
                lines.append(f"- {_clip(f, 300)}")
    cmds = _as_list(cap.get("commands"))[:30]
    if cmds:
        lines.append("commands:")
        for c in cmds:
            if isinstance(c, dict):
                lines.append(
                    f"- `{_clip(c.get('cmd'), 300)}` → exit {c.get('exit', '?')}; "
                    f"{_clip(c.get('summary'), 300)}"
                )
            else:
                lines.append(f"- `{_clip(c, 300)}`")
    decisions = _as_list(cap.get("decisions"))[:20]
    if decisions:
        lines.append("decisions:")
        for d in decisions:
            if isinstance(d, dict):
                lines.append(
                    f"- {_clip(d.get('decision'), 500)} — причина: {_clip(d.get('rationale'), 500)}"
                )
            else:
                lines.append(f"- {_clip(d, 500)}")

    artifacts = _as_list(cap.get("artifacts"))[:20]
    if artifacts:
        lines.append("artifacts:")
        total = 0
        for a in artifacts:
            if not isinstance(a, dict):
                lines.append(f"- {_clip(a, 300)}")
                continue
            # One contract with capture.py: artifacts[].path is relative to the
            # Wiki root (``raw/artifacts/<date>/…``); an absolute path is accepted
            # only when it still resolves inside the root.
            rel = str(a.get("path") or a.get("stored") or "")
            lines.append(
                f"- {_clip(rel, 300)} [{_clip(a.get('kind'), 40)}, {a.get('bytes', '?')} B]"
            )
            if not rel or total >= ARTIFACT_TOTAL_BYTES:
                continue
            cand = Path(rel).expanduser() if os.path.isabs(rel) else root / rel
            try:
                cand = cand.resolve()
                cand.relative_to(root.resolve())
            except (OSError, RuntimeError, ValueError):
                continue
            if not cand.is_file() or cand.is_symlink():
                continue
            if cand.suffix.lower() not in TEXT_SUFFIXES:
                continue
            room = max(0, min(ARTIFACT_MAX_BYTES, ARTIFACT_TOTAL_BYTES - total))
            if room < 200:
                continue
            excerpt = read_text(cand, room)
            total += len(excerpt)
            lines.append("~~~text")
            lines.append(excerpt)
            lines.append("~~~")

    notes = cap.get("notes")
    if notes:
        lines.append("notes: " + _clip(notes, 2000))
    text = "\n".join(lines)
    return (
        {
            "kind": "capture",
            "label": f"capture {cap.get('id') or path.stem}",
            "path": path,
            "text": text,
            "cap": 6000,
            "priority": 0,
            "captured": len(files) + len(cmds) + len(decisions),
        },
        "",
    )


def collect_queue(inbox: Path, root: Path, day: str) -> tuple[list[dict], list[str]]:
    """Read <root>/.inbox/*.json (one capture per file), oldest first."""
    items, warnings = [], []
    if not inbox.is_dir():
        return items, warnings
    files = sorted(p for p in inbox.glob("*.json") if p.is_file())
    for p in files:
        item, warning = read_capture(p, root, day)
        if warning:
            warnings.append(warning)
        if item:
            items.append(item)
    items.sort(key=lambda i: str(i.get("label", "")))
    return items, warnings


def collect_inputs(
    day: str, bank: Path, skills_root: Path, root: Path | None = None, inbox: Path | None = None
) -> list[dict]:
    items: list[dict] = []
    if inbox and root:
        queue_items, _ = collect_queue(inbox, root, day)
        items.extend(queue_items)
    prog = bank / "progress.md"
    for i, (head, body) in enumerate(progress_sections(prog, day), 1):
        items.append(
            {
                "kind": "progress",
                "label": f"progress.md § {head}",
                "path": prog,
                "text": body,
                "cap": 4500,
                "priority": 1,
            }
        )
    notes_dir = bank / "notes"
    if notes_dir.is_dir():
        for p in sorted(notes_dir.glob("*.md")):
            try:
                mday = datetime.fromtimestamp(p.stat().st_mtime).date().isoformat()
            except OSError:
                continue
            if mday == day:
                items.append(
                    {
                        "kind": "note",
                        "label": f"notes/{p.name}",
                        "path": p,
                        "text": read_text(p),
                        "cap": 7000,
                        "priority": 2,
                    }
                )
    for name, cap in (("agreements.md", 3500), ("orchestrator-console.md", 2500)):
        p = bank / name
        if p.is_file():
            items.append(
                {
                    "kind": "bank",
                    "label": name,
                    "path": p,
                    "text": read_text(p),
                    "cap": cap,
                    "priority": 3,
                }
            )

    # Skills: paths + description only, never full text.
    cutoff = datetime.now().timestamp() - 24 * 3600
    skill_lines: list[str] = []
    self_dir = (skills_root / "wiki-curator").resolve()
    if skills_root.is_dir():
        for p in sorted(skills_root.rglob("SKILL.md")):
            parts = set(p.parts)
            if parts & {".hub", ".locks"}:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if day == local_today():
                fresh = st.st_mtime >= cutoff
            else:
                fresh = datetime.fromtimestamp(st.st_mtime).date().isoformat() == day
            if not fresh or p.parent.resolve() == self_dir:
                continue
            desc = extract_description(p)
            try:
                rel = p.relative_to(Path.home())
            except ValueError:
                rel = p
            skill_lines.append(f"- {rel} — {desc or 'без description'}")
    if skill_lines:
        items.append(
            {
                "kind": "skills",
                "label": f"SKILL.md за 24ч ({len(skill_lines)})",
                "path": skills_root,
                "text": "\n".join(skill_lines),
                "cap": 4000,
                "priority": 4,
            }
        )
    return items


def existing_pages(wiki_dir: Path) -> list[dict]:
    out = []
    if not wiki_dir.is_dir():
        return out
    for p in sorted(wiki_dir.glob("*.md")):
        if p.name in {"index.md", "log.md"}:
            continue
        text = read_text(p)
        meta, body = parse_frontmatter(text)
        out.append(
            {
                "file": p.name,
                "title": page_title(body, p.stem),
                "status": meta.get("status", ""),
                "updated": meta.get("updated", ""),
                "text": text,
                "body": body,
            }
        )
    return out


# ---------------------------------------------------------------- payload


def _blen(text: str) -> int:
    return len(text.encode("utf-8"))


def fit_budget(parts: list[tuple[str, str]], header: str, limit: int) -> str:
    """Join labelled parts under a hard UTF-8 *byte* budget, trimming the largest."""
    kept = []
    remaining = limit - _blen(header) - 200
    for label, text in parts:
        if remaining <= 400:
            break
        chunk = text[: max(0, remaining // 2)]
        if len(text) > len(chunk):
            chunk += "\n… [обрезано по бюджету]"
        kept.append((label, chunk))
        remaining -= _blen(label) + _blen(chunk) + 12
    out = header + "\n\n".join(f"### {lab}\n~~~text\n{txt}\n~~~" for lab, txt in kept)
    while _blen(out) > limit and kept:
        prev = _blen(out)
        idx = max(range(len(kept)), key=lambda i: _blen(kept[i][1]))
        label, txt = kept[idx]
        over = _blen(out) - limit + 300
        new_len = max(400, len(txt) - over)
        kept[idx] = (label, txt[:new_len] + "\n… [обрезано по бюджету]")
        out = header + "\n\n".join(
            f"### {lab}\n~~~text\n{t}\n~~~" for lab, t in kept
        )
        if all(_blen(t) <= 450 for _, t in kept) or _blen(out) >= prev:
            break
    if _blen(out) > limit:  # pathological header: hard byte cut on a char boundary
        out = out.encode("utf-8")[:limit].decode("utf-8", "ignore")
    return out


def build_payload(
    day: str, items: list[dict], pages: list[dict], root: Path, queue_note: str = ""
) -> str:
    page_lines = []
    for p in pages:
        snippet = re.sub(r"\s+", " ", p["body"])[:220]
        page_lines.append(
            f"- [{p['title']}]({p['file']}) — status={p['status']}, updated={p['updated']}; {snippet}"
        )
    header = f"""# Wiki curator payload — {day}

## Задача
Ты куратор LLM Wiki. Ниже — дистиллированные входы за {day}: очередь capture от хука
(если есть) и знания из Memory Bank. Предложи не более {MAX_PAGES} тематических страниц вики:
новых или обновлений существующих. Верни ТОЛЬКО JSON.
{queue_note}

## Границы
- Wiki = долговременные переиспользуемые знания: архитектура, решения и причины, рабочие
  команды, проверенные факты, подводные камни.
- НЕ переноси состояние плана, stage-таблицы, DoD, счётчики, прогресс и «следующие шаги» —
  это Memory Bank. Максимум — ссылка на заметку-источник.
- Не дублируй существующие страницы: дополни их, если тема уже есть.
- Каждое утверждение должно опираться на входы. Противоречия не сглаживай, вынеси отдельно.
- Язык страниц — русский. Заголовок конкретный, без дат и номеров стадий.

## Существующие страницы
{chr(10).join(page_lines) if page_lines else '- (пока нет)'}

## Формат ответа (строго JSON, без markdown-обёртки)
{{"pages":[{{"title":"Заголовок","slug":"kebab-case","summary":"1 строка",
"body":"Markdown без frontmatter, начинается с # Заголовок",
"topics":["тема"],"sources":["../../.memory-bank/progress.md"]}}],
"contradictions":[{{"topic":"...","claim_a":"...","source_a":"...","claim_b":"...","source_b":"..."}}],
"notes":"что отложено и почему"}}

## Источники (пути для поля sources указывай относительно {root / 'wiki'})
"""
    parts = []
    for it in items:
        text = it["text"].strip()
        if len(text) > it["cap"]:
            text = text[: it["cap"]] + "\n… [обрезано]"
        path_note = str(it["path"])
        parts.append((f"[{it['kind']}] {it['label']} ({path_note})", text))
    return fit_budget(parts, header, PAYLOAD_LIMIT)


# ---------------------------------------------------------------- model


def extract_json(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    if start == -1:
        raise ValueError("no JSON object in model output")
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(text[start : i + 1])
    raise ValueError("unbalanced JSON in model output")


def call_model(prompt: str, model: str, timeout: int) -> tuple[str | None, str]:
    exe = shutil.which("hermes")
    if not exe:
        return None, "hermes CLI не найден — payload сохранён, страницы готовит агент"
    cmd = [exe, "-z", prompt, "-t", "", "-m", model]
    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, cwd=str(Path.home())
        )
    except subprocess.TimeoutExpired:
        return None, f"hermes -z timeout {timeout}s — payload сохранён"
    if r.returncode != 0:
        eprint(r.stderr[-2000:])
        return None, f"hermes -z exit {r.returncode} — payload сохранён"
    out = r.stdout.strip()
    if not out:
        return None, "hermes -z вернул пустой ответ — payload сохранён"
    return out, f"hermes -z / {model}"


# ---------------------------------------------------------------- proposals


def resolve_sources(raw, wiki_dir: Path, allowed: list[Path], fallback: str) -> list[str]:
    vals = raw if isinstance(raw, list) else ([raw] if raw else [])
    allowed_res = {p.resolve() for p in allowed if p.exists()}
    out: list[str] = []
    for v in vals:
        if not isinstance(v, str) or not v.strip():
            continue
        v = v.strip()
        cand = Path(os.path.expanduser(v))
        if not cand.is_absolute():
            cand = (wiki_dir / v).resolve()
        if not cand.exists():
            continue
        try:
            rel = os.path.relpath(cand, wiki_dir)
        except ValueError:
            continue
        if allowed_res and cand not in allowed_res:
            continue
        if rel not in out:
            out.append(rel.replace(os.sep, "/"))
    if not out:
        out = [fallback]
    return out


def sanitize_links(body: str, known_titles: set[str], known_stems: set[str]) -> tuple[str, list[str]]:
    removed = []

    def repl(m):
        inner = m.group(1)
        parts = inner.split("|", 1)
        target = parts[0].strip()
        alias = parts[1] if len(parts) > 1 else target
        if (
            normalize_link_target(target) in known_titles
            or normalize_link_target(target) in known_stems
        ):
            return m.group(0)
        removed.append(target)
        return alias

    return re.sub(r"\[\[([^\]]+)\]\]", repl, body), removed


def make_pages(
    data: dict,
    day: str,
    root: Path,
    pages: list[dict],
    items: list[dict],
    max_pages: int,
) -> tuple[list[dict], list[str]]:
    wiki_dir = root / "wiki"
    titles = {normalize_link_target(p["title"]) for p in pages}
    stems = {normalize_link_target(p["file"]) for p in pages}
    allowed = [it["path"] for it in items if isinstance(it["path"], Path)]
    fallback = "../../.memory-bank/progress.md"
    for wanted_kind in ("progress", "bank", "note", "capture"):
        for it in items:
            if it.get("kind") != wanted_kind:
                continue
            cand = it.get("path")
            if isinstance(cand, Path) and cand.exists():
                try:
                    fallback = os.path.relpath(cand, wiki_dir).replace(os.sep, "/")
                except ValueError:
                    pass
                break
        if fallback != "../../.memory-bank/progress.md":
            break
    proposals, warnings = [], []
    used: set[str] = set()
    for raw in (data.get("pages") or [])[:max_pages]:
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("title") or "").strip()
        body = str(raw.get("body") or "").strip()
        if not title or not body:
            warnings.append("пропущена страница без title/body")
            continue
        if not body.lstrip().startswith("# "):
            body = f"# {title}\n\n{body}"
        slug = slugify(str(raw.get("slug") or title), fallback="page")
        if slug in {"index", "log"}:
            slug = f"{slug}-topic"
        base, n = slug, 2
        while slug in used:
            slug = f"{base}-{n}"
            n += 1
        used.add(slug)
        fname = f"{slug}.md"
        srcs = resolve_sources(raw.get("sources"), wiki_dir, allowed, fallback)
        body, removed = sanitize_links(body, titles, stems)
        if removed:
            warnings.append(f"{fname}: развёрнуты неизвестные ссылки: {', '.join(removed)}")
        meta = {
            "type": "topic",
            "status": raw.get("status") if raw.get("status") == "superseded" else "proposed",
            "updated": day,
            "sources": srcs,
        }
        proposals.append(
            {
                "file": fname,
                "title": title,
                "meta": meta,
                "body": body,
                "topics": [str(t) for t in (raw.get("topics") or []) if str(t).strip()],
                "summary": str(raw.get("summary") or "")[:300],
                "removed_links": removed,
            }
        )
        titles.add(normalize_link_target(title))
        stems.add(normalize_link_target(fname))
    return proposals, warnings


def write_proposals(root: Path, day: str, proposals: list[dict], pages: list[dict]) -> str:
    prop = root / ".proposed"
    prop.mkdir(parents=True, exist_ok=True)
    keep = {p["file"] for p in proposals}
    for old in prop.glob("*.md"):
        if old.name.startswith(("payload-", "consolidate-")):
            continue
        if old.name not in keep:
            old.unlink(missing_ok=True)
    existing = {p["file"]: p for p in pages}
    diff_chunks = []
    for p in proposals:
        text = render_page(p["meta"], p["body"])
        (prop / p["file"]).write_text(text, encoding="utf-8")
        old = existing.get(p["file"], {}).get("text", "")
        fromfile = f"wiki/{p['file']}" if old else "/dev/null"
        diff_chunks.extend(
            difflib.unified_diff(
                old.splitlines(True),
                text.splitlines(True),
                fromfile=fromfile,
                tofile=f".proposed/{p['file']}",
            )
        )
    (prop / "diff.patch").write_text("".join(diff_chunks), encoding="utf-8")
    return str(prop)


def propose(args) -> int:
    root = Path(args.root).expanduser().resolve()
    inbox = Path(args.inbox).expanduser() if args.inbox else root / ".inbox"
    items = collect_inputs(
        args.date,
        Path(args.bank).expanduser(),
        Path(args.skills).expanduser(),
        root=root,
        inbox=inbox,
    )
    queue_items, queue_warnings = collect_queue(inbox, root, args.date)
    queue_count = len(queue_items)
    queue_note = (
        f"Очередь capture: {queue_count} записей из {inbox}."
        if queue_count
        else f"Очередь capture пуста ({inbox}) — режим fallback: только Memory Bank."
    )
    pages = existing_pages(root / "wiki")
    payload = build_payload(args.date, items, pages, root, queue_note)
    prop = root / ".proposed"
    prop.mkdir(parents=True, exist_ok=True)
    payload_path = prop / f"payload-{args.date}.md"
    payload_path.write_text(payload, encoding="utf-8")

    raw, llm_desc = (None, "payload only (--no-model)")
    if not args.no_model:
        raw, llm_desc = call_model(payload, args.model, args.timeout)
    if not raw and args.model_output:
        raw = read_text(Path(args.model_output).expanduser())
        llm_desc = f"model output file {args.model_output}"

    proposals: list[dict] = []
    contradictions: list[dict] = []
    notes = ""
    warnings: list[str] = []
    parsed_ok = False
    if raw:
        try:
            data = extract_json(raw)
            proposals, warnings = make_pages(
                data, args.date, root, pages, items, args.max_pages
            )
            contradictions = [c for c in (data.get("contradictions") or []) if isinstance(c, dict)]
            notes = str(data.get("notes") or "")
            parsed_ok = True
        except (ValueError, json.JSONDecodeError) as exc:
            warning_path = prop / f"raw-model-{args.date}.txt"
            warning_path.write_text(raw, encoding="utf-8")
            eprint(f"Не удалось разобрать JSON модели: {exc}; сырой ответ: {warning_path}")
            llm_desc += f"; JSON parse error, raw: {warning_path}"

    if parsed_ok:
        write_proposals(root, args.date, proposals, pages)
    manifest = {
        "date": args.date,
        "llm": llm_desc,
        "payload": str(payload_path),
        "pages": [
            {
                "file": p["file"],
                "title": p["title"],
                "topics": p["topics"],
                "sources": p["meta"]["sources"],
                "summary": p["summary"],
            }
            for p in proposals
        ],
        "contradictions": contradictions,
        "notes": notes,
        "warnings": warnings + queue_warnings,
        "queue": {"dir": str(inbox), "count": queue_count, "mode": "queue+bank" if queue_count else "fallback-bank"},
    }
    (prop / f"manifest-{args.date}.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    names = [f"{p['file']} — «{p['title']}»" for p in proposals]
    topics = sorted({t for p in proposals for t in p["topics"]})
    if contradictions:
        contr = "; ".join(
            f"{c.get('topic', '?')}: {c.get('claim_a', '?')} ↔ {c.get('claim_b', '?')}"
            for c in contradictions[:2]
        )
    else:
        contr = "не найдено"
    print(
        "\n".join(
            [
                truncate_line(
                    f"📚 wiki-curator {args.date}: предложено {len(proposals)} стр. · источников {len(items)} (capture {queue_count}, bank {len(items) - queue_count})"
                ),
                truncate_line("Страницы: " + ("; ".join(names) if names else "—")),
                truncate_line("Темы: " + (", ".join(topics) if topics else "—")),
                truncate_line("Противоречия: " + contr),
                truncate_line(
                    f"Черновики: {prop} · diff.patch · LLM: {llm_desc} · ничего не применено."
                ),
            ]
        )
    )
    if proposals or args.no_model or (parsed_ok and raw):
        return 0
    return 3


# ---------------------------------------------------------------- wiki cli


def wiki_cli(args, command: str, timeout: int = 180) -> tuple[int, str, str]:
    cli = Path(args.wiki_cli).expanduser()
    # The runtime needs its isolated venv (fastembed); run.py is the portable launcher.
    runner = cli.parent / "run.py"
    if cli.name == "wiki.py" and runner.is_file():
        cli = runner
    cmd = [sys.executable, str(cli), command, "--root", str(Path(args.root).expanduser())]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)


def lint_report(args) -> tuple[list[dict], int]:
    rc, out, err = wiki_cli(args, "lint")
    data = None
    for stream in (out, err):
        if not stream.strip():
            continue
        try:
            data = json.loads(stream)
            break
        except json.JSONDecodeError:
            continue
    if not isinstance(data, dict):
        return ([{"kind": "lint_failed", "message": (err or out)[-500:]}], rc)
    return (data.get("issues") or [], rc)


def lint_errors(args) -> tuple[list[dict], str]:
    issues, rc = lint_report(args)
    errors = [i for i in issues if str(i.get("severity")).lower() == "error"]
    if rc != 0 and not errors:
        errors = [{"kind": "lint_failed", "message": f"exit {rc}: lint"}]
    return errors, ""


def snapshot(paths: list[Path]) -> dict[str, bytes | None]:
    snap = {}
    for p in paths:
        try:
            snap[str(p)] = p.read_bytes()
        except FileNotFoundError:
            snap[str(p)] = None
    return snap


def restore(snap: dict[str, bytes | None]) -> None:
    for name, data in snap.items():
        p = Path(name)
        if data is None:
            p.unlink(missing_ok=True)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)


def ensure_index(index_path: Path, entries: list[tuple[str, str]]) -> int:
    text = read_text(index_path)
    if not text:
        text = "# LLM Wiki\n\n"
    added = 0
    for fname, title in entries:
        if re.search(r"\]\(" + re.escape(fname) + r"\)", text):
            continue
        line = f"- [{title}]({fname})"
        lines = text.rstrip("\n").splitlines()
        pos = len(lines)
        for i in range(len(lines) - 1, -1, -1):
            if lines[i].startswith("- ["):
                pos = i + 1
                break
        lines.insert(pos, line)
        text = "\n".join(lines) + "\n"
        added += 1
    index_path.write_text(text, encoding="utf-8")
    return added


def append_log(log_path: Path, day: str, titles: list[str]) -> None:
    text = read_text(log_path)
    if not text:
        text = "# Журнал wiki\n\n"
    line = f"- {day} — wiki-curator: " + "; ".join(titles) + "."
    log_path.write_text(text.rstrip("\n") + "\n" + line + "\n", encoding="utf-8")


# ---------------------------------------------------------------- apply


def apply(args) -> int:
    root = Path(args.root).expanduser().resolve()
    wiki_dir = root / "wiki"
    prop = root / ".proposed"
    files = [
        p
        for p in sorted(prop.glob("*.md"))
        if not p.name.startswith(("payload-", "consolidate-", "diff"))
    ]
    if args.pages:
        wanted = {x.strip() for x in args.pages.split(",") if x.strip()}
        files = [p for p in files if p.name in wanted or p.stem in wanted]
    files = [p for p in files if p.name not in {"index.md", "log.md"}][: args.max_pages]
    if not files:
        print(
            "\n".join(
                [
                    f"📚 wiki-curator {args.date}: применять нечего",
                    "Страницы: —",
                    "Темы: —",
                    "Противоречия: —",
                    f"Черновики: {prop} пуст или не совпал с --pages; живая вики не изменена.",
                ]
            )
        )
        return 1

    touched = [wiki_dir / p.name for p in files]
    index_path, log_path = wiki_dir / "index.md", wiki_dir / "log.md"
    touched += [index_path, log_path]
    snap = snapshot(touched)
    titles = []
    try:
        for p in files:
            meta, body = parse_frontmatter(read_text(p))
            if not meta:
                raise ValueError(f"{p.name}: нет frontmatter")
            if not body.lstrip().startswith("# "):
                body = f"# {page_title(body, p.stem)}\n\n{body}"
            meta["type"] = meta.get("type") or "topic"
            meta["status"] = "current-synthesis"
            meta["updated"] = args.date
            if not meta.get("sources"):
                meta["sources"] = ["../../.memory-bank/progress.md"]
            if not CHANGELOG_RE.search(body):
                body = body.rstrip() + f"\n\n<!-- changelog: {args.date} wiki-curator apply -->\n"
            (wiki_dir / p.name).write_text(render_page(meta, body), encoding="utf-8")
            titles.append(page_title(body, p.stem))
        ensure_index(
            index_path,
            [(p.name, page_title(parse_frontmatter(read_text(wiki_dir / p.name))[1], p.stem)) for p in files],
        )
        append_log(log_path, args.date, titles)
        rc_idx, out_idx, err_idx = wiki_cli(args, "index")
        errors, _ = lint_errors(args)
    except Exception as exc:  # noqa: BLE001 - rollback any own failure
        restore(snap)
        wiki_cli(args, "index")
        print(
            "\n".join(
                [
                    f"📚 wiki-curator {args.date}: ОТКАТ — ошибка применения",
                    f"Причина: {truncate_line(str(exc), 300)}",
                    f"Страницы: {', '.join(p.name for p in files)}",
                    "Вики восстановлена из снимка; index пересобран.",
                    f"Черновики сохранены в {prop}; нужно вмешательство.",
                ]
            )
        )
        return 2

    if errors:
        detail = "; ".join(
            f"{e.get('kind')}: {e.get('path', '')} {e.get('target', '')}".strip()
            for e in errors[:3]
        )
        restore(snap)
        wiki_cli(args, "index")
        print(
            "\n".join(
                [
                    f"📚 wiki-curator {args.date}: ОТКАТ — lint нашёл {len(errors)} ошибок",
                    truncate_line(f"Страницы: {', '.join(p.name for p in files)}"),
                    truncate_line(f"Ошибки: {detail}"),
                    f"index exit={rc_idx}; вики восстановлена из снимка, index пересобран.",
                    f"Черновики остались в {prop}; ничего не применено.",
                ]
            )
        )
        return 2
    print(
        "\n".join(
            [
                f"📚 wiki-curator {args.date}: применено {len(files)} стр.",
                truncate_line("Страницы: " + "; ".join(p.name for p in files)),
                f"index: exit={rc_idx}; lint: 0 ошибок",
                "index.md и log.md обновлены; changelog добавлен в каждую страницу.",
                f"Живая вики: {wiki_dir}",
            ]
        )
    )
    return 0


# ---------------------------------------------------------------- consolidate


def load_pages(wiki_dir: Path) -> list[dict]:
    out = []
    for p in sorted(wiki_dir.glob("*.md")):
        if p.name in {"index.md", "log.md"}:
            continue
        text = read_text(p)
        meta, body = parse_frontmatter(text)
        words = {
            w.lower()
            for w in re.findall(r"[A-Za-zА-Яа-яЁё0-9]{4,}", body)
            if w.lower() not in {"этот", "который", "также", "более", "может", "нужно"}
        }
        out.append(
            {
                "path": p,
                "file": p.name,
                "meta": meta,
                "body": body,
                "title": page_title(body, p.stem),
                "updated": str(meta.get("updated", "")),
                "status": str(meta.get("status", "")),
                "words": words,
            }
        )
    return out


def jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def consolidate(args) -> int:
    root = Path(args.root).expanduser().resolve()
    wiki_dir = root / "wiki"
    pages = load_pages(wiki_dir)
    dup_pairs = []
    for i in range(len(pages)):
        for j in range(i + 1, len(pages)):
            a, b = pages[i], pages[j]
            same_title = normalize_link_target(a["title"]) == normalize_link_target(b["title"])
            jac = jaccard(a["words"], b["words"])
            ratio = difflib.SequenceMatcher(None, a["body"][:4000], b["body"][:4000]).ratio()
            if same_title or jac >= args.dup_threshold or ratio >= 0.82:
                dup_pairs.append((a, b, same_title, jac, ratio))

    issues, lint_rc = lint_report(args)
    errors = [e for e in issues if str(e.get("severity")).lower() == "error"]
    if lint_rc != 0 and not errors:
        errors = [{"kind": "lint_failed", "message": f"exit {lint_rc}"}]
    orphan_issues = [e for e in issues if "orphan" in str(e.get("kind", "")).lower()]
    broken_issues = [
        e for e in issues if re.search(r"link|broken|ambiguous", str(e.get("kind", "")), re.I)
    ]
    stale = []
    today = datetime.fromisoformat(args.date)
    for p in pages:
        try:
            upd = datetime.fromisoformat(p["updated"])
        except ValueError:
            continue
        if (today - upd).days >= args.stale_days:
            stale.append(p)

    title_map: dict[str, list[dict]] = {}
    for p in pages:
        title_map.setdefault(normalize_link_target(p["title"]), []).append(p)
    link_fixes: list[tuple[Path, str, str]] = []
    unresolved_links = []
    seen_fix = set()
    for issue in broken_issues:
        target = str(issue.get("target") or "").strip()
        path = wiki_dir / Path(str(issue.get("path") or "")).name
        cands = title_map.get(normalize_link_target(target), [])
        if len(cands) == 1 and path.exists() and (str(path), target) not in seen_fix:
            link_fixes.append((path, target, cands[0]["title"]))
            seen_fix.add((str(path), target))
        else:
            unresolved_links.append(f"{issue.get('path')}: [[{target}]] ({issue.get('kind')})")

    supersede: list[tuple[dict, dict]] = []
    for a, b, same_title, _jac, _ratio in dup_pairs:
        old, new = (a, b) if str(a["updated"]) <= str(b["updated"]) else (b, a)
        if old["status"] != "superseded":
            supersede.append((old, new))

    report_path = root / ".proposed" / f"consolidate-{args.date}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# Consolidate report — {args.date}",
        "",
        f"Страниц: {len(pages)}; пар дублей: {len(dup_pairs)}; stale ≥{args.stale_days}д: {len(stale)}",
        "",
        "## Дубли",
    ]
    if dup_pairs:
        for a, b, same_title, jac, ratio in dup_pairs:
            lines.append(
                f"- {a['file']} ↔ {b['file']}: title={same_title}, jaccard={jac:.2f}, text={ratio:.2f}"
            )
    else:
        lines.append("- нет")
    lines += ["", "## Stale"]
    lines += [f"- {p['file']} — updated={p['updated']}, status={p['status']}" for p in stale] or ["- нет"]
    lines += ["", "## Orphans"]
    lines += [f"- {e.get('path')} ({e.get('kind')})" for e in orphan_issues] or ["- нет"]
    lines += ["", "## Битые/ambiguous ссылки"]
    lines += [f"- {u}" for u in unresolved_links] or ["- нет"]
    lines += ["", "## Автоисправимые ссылки"]
    lines += [f"- {p.name}: [[{old}]] → [[{new}]]" for p, old, new in link_fixes] or ["- нет"]
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    changed = 0
    if args.apply and (supersede or link_fixes or pages):
        targets = [p["path"] for p in pages] + [wiki_dir / "index.md", wiki_dir / "log.md"]
        snap = snapshot(targets)
        try:
            for old, new in supersede:
                text = read_text(old["path"])
                meta, body = parse_frontmatter(text)
                meta["status"] = "superseded"
                old["path"].write_text(render_page(meta, body), encoding="utf-8")
                changed += 1
            for path, old_link, new_title in link_fixes:
                text = read_text(path)
                text = re.sub(
                    r"\[\[" + re.escape(old_link) + r"(\|[^\]]+)?\]\]",
                    lambda m: f"[[{new_title}{m.group(1) or ''}]]",
                    text,
                )
                path.write_text(text, encoding="utf-8")
                changed += 1
            changed += ensure_index(
                wiki_dir / "index.md", [(p["file"], p["title"]) for p in pages]
            )
            wiki_cli(args, "index")
            new_errors, _ = lint_errors(args)
        except Exception as exc:  # noqa: BLE001
            restore(snap)
            wiki_cli(args, "index")
            print(
                "\n".join(
                    [
                        f"🧹 wiki-curator consolidate {args.date}: ОТКАТ — {exc}",
                        "Вики восстановлена из снимка, index пересобран.",
                        f"Отчёт: {report_path}",
                        "Ничего не применено.",
                        "Нужно ручное вмешательство.",
                    ]
                )
            )
            return 2
        if new_errors:
            restore(snap)
            wiki_cli(args, "index")
            print(
                "\n".join(
                    [
                        f"🧹 wiki-curator consolidate {args.date}: ОТКАТ — lint {len(new_errors)} ошибок",
                        truncate_line(
                            "; ".join(
                                f"{e.get('kind')}: {e.get('path', '')}" for e in new_errors[:3]
                            )
                        ),
                        f"Изменений до отката: {changed}",
                        f"Отчёт: {report_path}",
                        "Вики восстановлена; ничего не применено.",
                    ]
                )
            )
            return 2

    print(
        "\n".join(
            [
                truncate_line(
                    f"🧹 wiki-curator consolidate {args.date}: {len(pages)} стр., дублей {len(dup_pairs)}, stale {len(stale)}"
                ),
                truncate_line(
                    "Superseded: " + (", ".join(o["file"] for o, _ in supersede) if supersede else "—")
                ),
                truncate_line(
                    f"Orphans: {len(orphan_issues)}; битых/ambiguous ссылок: {len(unresolved_links)}; автофикс: {len(link_fixes)}"
                ),
                truncate_line(
                    ("Применено изменений: " + str(changed)) if args.apply else "Режим отчёта: вики не изменена"
                ),
                f"Отчёт: {report_path}",
            ]
        )
    )
    return 0


# ---------------------------------------------------------------- main


def main() -> int:
    ap = argparse.ArgumentParser(description="Curate the LLM Wiki from Memory Bank knowledge")
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--bank", default=str(DEFAULT_BANK))
    ap.add_argument("--skills", default=str(DEFAULT_SKILLS))
    ap.add_argument("--inbox", default="", help="capture queue (default <root>/.inbox)")
    ap.add_argument("--wiki-cli", default=os.environ.get("WIKI_CLI", str(DEFAULT_CLI)))
    ap.add_argument("--date", default=local_today())
    ap.add_argument("--model", default=os.environ.get("WIKI_CURATOR_MODEL", DEFAULT_MODEL))
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--max-pages", type=int, default=MAX_PAGES)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--consolidate", action="store_true")
    ap.add_argument("--pages", default="")
    ap.add_argument("--no-model", action="store_true")
    ap.add_argument("--model-output", default="")
    ap.add_argument("--stale-days", type=int, default=60)
    ap.add_argument("--dup-threshold", type=float, default=0.55)
    args = ap.parse_args()
    args.max_pages = max(1, min(args.max_pages, MAX_PAGES))
    if args.consolidate:
        return consolidate(args)
    if args.apply:
        return apply(args)
    return propose(args)


if __name__ == "__main__":
    sys.exit(main())
