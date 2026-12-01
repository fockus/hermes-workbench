#!/usr/bin/env python3
"""Deterministic turn capture (layer 1 of the LLM Wiki auto-fill).

Reads one JSON record describing a finished turn (stdin or ``--file``) and
writes it as a capture record into

    <root>/.inbox/<YYYY-MM-DD>/<session8>-<turn8>.json

copying qualifying artifacts into ``<root>/raw/artifacts/<YYYY-MM-DD>/``.

Contract (see ``references/capture.md``):

* stdlib only, no imports outside the standard library;
* deterministic: same input -> same paths, same bytes (modulo ``captured_at``);
* idempotent: an existing record with the same content hash is left untouched;
* bounded: <= 50 files hashed and <= 20 MB copied per turn;
* fail-open: every error is one line in ``<root>/.inbox/.capture.log`` and the
  process still exits 0, because it runs at the end of a user's turn.
"""

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

VERSION = 1
QUEUE_SCHEMA = "wiki-capture/v1"          # schema tag layer 2 (curate.py) validates
DEFAULT_MAX_FILE_BYTES = 5_000_000        # mirrors .wiki.json max_file_bytes
MAX_FILES = 50                            # files hashed / considered per turn
MAX_TOTAL_BYTES = 20_000_000              # bytes copied per turn
MAX_COMMAND_CHARS = 200                   # terminal target already clipped by the hook
MAX_NOTES = 40
MAX_TASK_CHARS = 2000                     # task.summary / task.goal cap

# Copyable artifact extensions -> record ``kind``.
KINDS = {
    ".md": "markdown", ".markdown": "markdown", ".txt": "text", ".json": "json",
    ".jsonl": "jsonl", ".csv": "csv", ".yaml": "yaml", ".yml": "yaml",
    ".pdf": "pdf", ".png": "image", ".jpg": "image", ".jpeg": "image",
    ".svg": "image", ".html": "html",
}

# Path segments that never carry a durable artifact: caches, scratch space, VCS,
# dependency trees. Compared lower-case against every path part below $HOME.
DENY_PARTS = {
    "cache", "caches", "scratch", "tmp", "temp", ".cache", ".tmp", ".trash",
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__",
    "site-packages", ".inbox", ".index",
}

REDIRECT = re.compile(r">>?\s*([^\s;&|]+)")
OUTPUT_FLAG = re.compile(r"(?:-o|--out|--output)(?:=|\s+)([^\s;&|]+)")
SCRUB_PATTERNS = (
    re.compile(r"(?i)\b(api[_-]?key|token|secret|password|passwd|passphrase|client[_-]?secret)\b"
               r"(\s*[=:]\s*)(\S+)"),
    re.compile(r"\b(sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})"),
    re.compile(r"(?i)\b(bearer)\s+([A-Za-z0-9._~+/-]{12,}=*)"),
)
SAFE_ID = re.compile(r"[^A-Za-z0-9_-]+")


# --------------------------------------------------------------------- basics

def _now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _log(root, message):
    """One line into .inbox/.capture.log; never raises."""
    try:
        log_dir = Path(root) / ".inbox"
        log_dir.mkdir(parents=True, exist_ok=True)
        line = "%s\t%s\n" % (_now(), str(message).replace("\n", " ")[:500])
        with open(log_dir / ".capture.log", "a", encoding="utf-8") as handle:
            handle.write(line)
    except Exception:
        pass


def _int(value, default):
    return value if type(value) is int and value >= 0 else default


def _text(value, limit):
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    value = value.replace("\r", " ").replace("\n", " ").strip()
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


def _scrub(text):
    """Redact obvious credential shapes from a command line."""
    out = str(text or "")
    out = SCRUB_PATTERNS[0].sub(lambda m: m.group(1) + m.group(2) + "***", out)
    out = SCRUB_PATTERNS[1].sub("***", out)
    out = SCRUB_PATTERNS[2].sub(lambda m: m.group(1) + " ***", out)
    return out


def _slug(value, width=8):
    cleaned = SAFE_ID.sub("", str(value or ""))
    return (cleaned[:width] or ("unknown"[:width]))


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(262_144), b""):
            digest.update(block)
    return digest.hexdigest()


def _load_config(root):
    """max_file_bytes from .wiki.json, else the wiki default."""
    limit = DEFAULT_MAX_FILE_BYTES
    try:
        data = json.loads((Path(root) / ".wiki.json").read_text(encoding="utf-8"))
        if isinstance(data, dict):
            limit = _int(data.get("max_file_bytes"), limit)
    except (OSError, ValueError):
        pass
    return {"max_file_bytes": limit}


# ------------------------------------------------------------ path admission

def _home():
    try:
        return Path(os.environ.get("HOME") or Path.home()).resolve()
    except OSError:
        return None


def _under_home(path, home):
    try:
        path.relative_to(home)
        return True
    except ValueError:
        return False


def _artifact_reason(path, max_bytes, home):
    """None when *path* may be copied, else the machine-readable refusal reason."""
    if home is None:
        return "no_home"
    try:
        resolved = Path(path).expanduser()
        # lstat first: a symlink is never copied, so capture cannot be steered
        # out of $HOME through a link planted in a scratch folder.
        stat = resolved.lstat()
    except (OSError, RuntimeError, ValueError):
        return "missing"
    if not os.path.isfile(resolved) or os.path.islink(resolved):
        return "not_regular_file"
    try:
        resolved = resolved.resolve(strict=True)
    except (OSError, RuntimeError):
        return "missing"
    if not _under_home(resolved, home):
        return "outside_home"
    if resolved == home:
        return "not_regular_file"
    parts = [part.lower() for part in resolved.relative_to(home).parts[:-1]]
    if any(part in DENY_PARTS for part in parts):
        return "excluded_dir"
    if resolved.suffix.lower() not in KINDS:
        return "extension"
    if stat.st_size <= 0:
        return "empty"
    if stat.st_size > max_bytes:
        return "too_large"
    return None


# --------------------------------------------------------------- record parts

def _candidate_paths(record):
    """Ordered, de-duplicated artifact candidates: written files, explicit
    artifacts, and command output targets (``>``/``-o``)."""
    seen, ordered = set(), []

    def add(raw):
        if not isinstance(raw, str) or not raw.strip() or len(raw) > 4096:
            return
        value = raw.strip().strip("'\"")
        if not value:
            return
        if value.startswith("~/"):
            home = _home()
            if home is None:
                return
            value = str(home / value[2:])
        if not os.path.isabs(value):
            return
        key = os.path.normpath(value)
        if key in seen:
            return
        seen.add(key)
        ordered.append(key)

    for entry in record.get("files_written") or []:
        if isinstance(entry, dict):
            add(entry.get("path"))
        else:
            add(entry)
    for entry in record.get("artifacts") or []:
        if isinstance(entry, dict):
            add(entry.get("src") or entry.get("path"))
        else:
            add(entry)
    for entry in record.get("commands") or []:
        cmd = entry.get("cmd") if isinstance(entry, dict) else entry
        if not isinstance(cmd, str):
            continue
        for match in REDIRECT.findall(cmd):
            add(match)
        for match in OUTPUT_FLAG.findall(cmd):
            add(match)
    return ordered


def _files_written(record, max_bytes):
    """Stat + hash the files this turn wrote (metadata only, never content)."""
    out, seen = [], set()
    for entry in record.get("files_written") or []:
        raw = entry.get("path") if isinstance(entry, dict) else entry
        if not isinstance(raw, str) or not raw.strip():
            continue
        if raw in seen or len(out) >= MAX_FILES:
            continue
        seen.add(raw)
        item = {"path": raw, "size": None, "sha256": None, "kind": "other", "action": "write"}
        try:
            target = Path(raw).expanduser()
            if target.is_file() and not target.is_symlink():
                stat = target.stat()
                item["size"] = stat.st_size
                item["kind"] = KINDS.get(target.suffix.lower(), "other")
                if stat.st_size <= max_bytes:
                    item["sha256"] = _sha256(target)
            action = entry.get("action") if isinstance(entry, dict) else None
            if isinstance(action, str) and action:
                item["action"] = _text(action, 20)
        except (OSError, RuntimeError, ValueError):
            pass
        out.append(item)
    return out


def _commands(record):
    out = []
    for entry in record.get("commands") or []:
        if isinstance(entry, str):
            out.append({"cmd": _text(_scrub(entry), MAX_COMMAND_CHARS), "ok": True,
                        "exit": None, "summary": ""})
            continue
        if not isinstance(entry, dict):
            continue
        cmd = entry.get("cmd")
        if not isinstance(cmd, str) or not cmd.strip():
            continue
        out.append({
            "cmd": _text(_scrub(cmd), MAX_COMMAND_CHARS),
            "ok": bool(entry.get("ok", True)),
            "exit": entry.get("exit") if type(entry.get("exit")) is int else None,
            "summary": _text(entry.get("summary"), 200),
        })
        if len(out) >= 50:
            break
    return out


def _notes(record):
    out = []
    for entry in record.get("notes") or []:
        text = _text(_scrub(entry), 500)
        if text:
            out.append(text)
        if len(out) >= MAX_NOTES:
            break
    return out


def _task_text(value):
    """One scrubbed, bounded task field; '' for anything but a string."""
    return _text(_scrub(value), MAX_TASK_CHARS) if isinstance(value, str) else ""


def _task(record, status):
    """``task`` block: the turn's summary/goal when the hook supplied them."""
    task = record.get("task")
    summary = goal = ""
    if isinstance(task, dict):
        summary = _task_text(task.get("summary"))
        goal = _task_text(task.get("goal"))
    elif isinstance(task, str):
        summary = _task_text(task)
    if not summary:
        summary = _task_text(record.get("summary"))
    block = {"summary": summary, "status": status}
    if goal:
        block["goal"] = goal
    return block


def _hash_index(path):
    index = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines()[-5000:]:
            digest, _, rel = line.partition("\t")
            digest = digest.strip()
            if len(digest) == 64 and rel.strip():
                index[digest] = rel.strip()
    except OSError:
        pass
    return index


def _store_artifacts(record, root, max_bytes):
    """Copy admitted artifacts into raw/artifacts/<day>/; return record entries."""
    home = _home()
    stored, budget, index_path = [], MAX_TOTAL_BYTES, root / ".inbox" / ".hashes"
    index = _hash_index(index_path)
    new_lines = []
    day = _now()[:10]

    for candidate in _candidate_paths(record)[: MAX_FILES * 2]:
        if len(stored) >= MAX_FILES or budget <= 0:
            break
        if _artifact_reason(candidate, max_bytes, home) is not None:
            continue
        try:
            source = Path(candidate).resolve(strict=True)
            size = source.stat().st_size
            digest = _sha256(source)
        except (OSError, RuntimeError, ValueError):
            continue
        if digest in index:
            stored.append({"src": str(source), "stored": index[digest],
                           "path": index[digest], "bytes": size, "sha256": digest,
                           "kind": KINDS.get(source.suffix.lower(), "other"),
                           "dedup": True})
            continue
        if size > budget:
            continue
        rel = "raw/artifacts/%s/%s-%s%s" % (
            day, _slug(source.stem, 60), digest[:8], source.suffix.lower())
        target = root / rel
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".part")
            with open(source, "rb") as src, open(tmp, "wb") as dst:
                for block in iter(lambda: src.read(262_144), b""):
                    dst.write(block)
            os.replace(tmp, target)
        except OSError as exc:
            _log(root, "artifact copy failed %s: %s" % (candidate, exc))
            continue
        budget -= size
        index[digest] = rel
        new_lines.append("%s\t%s\n" % (digest, rel))
        stored.append({"src": str(source), "stored": rel, "path": rel, "bytes": size,
                       "sha256": digest, "kind": KINDS.get(source.suffix.lower(), "other"),
                       "dedup": False})

    if new_lines:
        try:
            index_path.parent.mkdir(parents=True, exist_ok=True)
            with open(index_path, "a", encoding="utf-8") as handle:
                handle.writelines(new_lines)
        except OSError:
            pass
    return stored


def _tools(record):
    out = []
    for entry in record.get("tools") or []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        out.append({
            "name": _text(name, 64),
            "target": _text(_scrub(entry.get("target")), MAX_COMMAND_CHARS),
            "ok": bool(entry.get("ok", True)),
        })
        if len(out) >= MAX_FILES * 4:
            break
    return out


# ------------------------------------------------------------------- assembly

def build(record, root, cfg, day):
    session_id = str(record.get("session_id") or "")
    turn_id = str(record.get("turn_id") or "")
    tool_list = _tools(record)
    files = _files_written(record, cfg["max_file_bytes"])
    commands = _commands(record)
    artifacts = _store_artifacts(record, root, cfg["max_file_bytes"])
    completed = bool(record.get("completed", True))
    interrupted = bool(record.get("interrupted", False))
    status = "interrupted" if interrupted else ("completed" if completed else "stopped")
    captured_at = _now()

    return {
        "version": VERSION,
        "schema": QUEUE_SCHEMA,
        "id": "%s-%s" % (_slug(session_id), _slug(turn_id)),
        "captured_at": captured_at,
        "created_at": captured_at,
        "session_id": session_id[:200],
        "turn_id": turn_id[:200],
        "task_id": str(record.get("task_id") or "")[:200] or None,
        "platform": str(record.get("platform") or "")[:64] or None,
        "model": str(record.get("model") or "")[:128] or None,
        "completed": completed,
        "interrupted": interrupted,
        "turn_exit_reason": str(record.get("turn_exit_reason") or "")[:64] or None,
        "status": status,
        "task": _task(record, status),
        "tools": tool_list,
        "files_written": files,
        "files_touched": [{"path": f["path"], "action": f["action"],
                           "bytes": f["size"]} for f in files],
        "commands": commands,
        "decisions": [],
        "artifacts": artifacts,
        "notes": _notes(record),
        "day": day,
        "content_sha256": hashlib.sha256(
            json.dumps(record, sort_keys=True, ensure_ascii=False,
                       default=str).encode("utf-8")).hexdigest(),
    }


def _write(root, payload, day, record):
    folder = root / ".inbox" / day
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / ("%s.json" % payload["id"])
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = None
        if isinstance(existing, dict) and existing.get("content_sha256") == payload["content_sha256"]:
            return path, "duplicate"
        _log(root, "record exists with other content, left untouched: %s" % path.name)
        return path, "exists"
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=False) + "\n",
                   encoding="utf-8")
    os.replace(tmp, path)
    # Flat alias for readers that glob .inbox/*.json instead of recursing into the
    # dated folder. A hardlink keeps one inode and one copy of the bytes; a relative
    # symlink is the fallback on filesystems without link support.
    flat = root / ".inbox" / path.name
    try:
        if not flat.exists():
            os.link(path, flat)
    except OSError:
        try:
            if not flat.exists():
                os.symlink(os.path.join(day, path.name), flat)
        except OSError:
            pass
    return path, "new"


def run(argv):
    parser = argparse.ArgumentParser(
        description="Deterministic turn capture (layer 1 of the LLM Wiki auto-fill).",
        epilog="Reads one JSON turn record from stdin or --file and appends it to "
               "<root>/.inbox/<YYYY-MM-DD>/<session8>-<turn8>.json.",
    )
    parser.add_argument("--root", required=True, help="Wiki root whose .inbox/ receives the record")
    parser.add_argument("--file", default="", help="JSON turn record (stdin when omitted)")
    args, _ = parser.parse_known_args(argv)

    root = Path(args.root).expanduser().resolve()
    if not root.is_dir():
        raise ValueError("wiki root not found: %s" % root)

    if args.file:
        raw = Path(args.file).read_text(encoding="utf-8")
    else:
        raw = sys.stdin.read()
    record = json.loads(raw)
    if not isinstance(record, dict):
        raise ValueError("capture input must be a JSON object")

    cfg = _load_config(root)
    day = _now()[:10]
    payload = build(record, root, cfg, day)
    path, state = _write(root, payload, day, record)
    if args.file and ".stage" in Path(args.file).parts:
        try:
            Path(args.file).unlink()
        except OSError:
            pass
    return {"ok": True, "path": str(path), "state": state,
            "artifacts": len(payload["artifacts"])}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    root_hint = ""
    try:
        if "--root" in argv:
            root_hint = argv[argv.index("--root") + 1]
        result = run(argv)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:  # fail-open: a broken capture never breaks a turn
        _log(root_hint or ".", "capture failed: %s: %s" % (type(exc).__name__, exc))
        print(json.dumps({"ok": False, "error": str(exc)[:300]}, ensure_ascii=False))
        return 0


if __name__ == "__main__":
    sys.exit(main())
