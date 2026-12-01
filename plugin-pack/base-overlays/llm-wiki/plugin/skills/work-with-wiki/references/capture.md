# Turn capture (layer 1)

Deterministic capture is the cheap, always-on half of Wiki auto-fill. At the end of
every completed turn the `llm-wiki` plugin writes one JSON record describing what the
turn touched into the Wiki's inbox. It never summarizes, never summarizes with a model,
never edits a page: it only records facts. Layer 2 (`scripts/curate.py`) reads the
inbox and decides what, if anything, becomes a Wiki page.

Two moving parts:

| Part | Where | What it does |
|---|---|---|
| Buffer (memory only) | `__init__.py` hooks | `post_tool_call` appends `{name, target, ok}` per tool call |
| Writer (files only) | `scripts/capture.py` | `on_session_end` spawns it once per completed turn; it owns every file write |

The hooks never raise and never touch the wiki on the hot path, so a capture bug can
only cost a record — never a turn.

## What gets captured

Per completed turn (`completed=True`, not `failed`, not `interrupted`):

- `tools` — one entry per tool call: `name`, `target`, `ok`.
  `target` is the file path for `write_file` / `patch`, and the **first 200 characters**
  of the command for `terminal`. Every other tool records its name only.
- `files_written` — stat + `sha256` + `kind` of the paths written by `write_file` /
  `patch` (metadata only, never content).
- `commands` — the terminal command lines, clipped to 200 characters and scrubbed of
  credential shapes.
- `artifacts` — files *copied* into `raw/artifacts/<YYYY-MM-DD>/` (see below).
- `task.summary` — the turn's final assistant text, whitespace-collapsed and clipped to
  2000 characters (the hook already clips it to 400); `task.goal` — the turn's user
  message, same clip, present only when the model actually saw one.
- turn metadata: `session_id`, `turn_id`, `task_id`, `platform`, `model`, `status`.

Interrupted, failed and tool-less turns write nothing; their buffers are dropped.

## What never gets captured

- **Secrets.** No environment, no message text, no tool arguments beyond the two
  targets above. Commands are clipped to 200 chars and redacted for
  `key=/token:/secret=/password=`, `sk-…`/`ghp_…`/`xox…` tokens and `Bearer …`.
- **Caches and scratch space.** An artifact is refused when any directory between
  `$HOME` and the file is `cache`, `caches`, `scratch`, `tmp`, `temp`, `.cache`,
  `.tmp`, `.trash`, `.git`, `.hg`, `.svn`, `node_modules`, `.venv`, `venv`,
  `__pycache__`, `site-packages`, `.inbox` or `.index`.
- **Anything outside `$HOME`**, anything that is a symlink, anything not a regular
  file, and empty files.
- **Big files.** Above `max_file_bytes` from `.wiki.json` (default 5 000 000 B) the
  file is not copied. There is also a hard per-turn budget: at most 50 files and
  20 000 000 B copied, so one wild turn cannot flood the queue.
- **Extensions outside the allowlist**: `md`, `markdown`, `txt`, `json`, `jsonl`,
  `csv`, `yaml`, `yml`, `pdf`, `png`, `jpg`, `jpeg`, `svg`, `html`. Extend `KINDS`
  in `capture.py` when a new kind must be admitted — layer 2 only reads text
  excerpts, so a non-text kind is copied and listed, never quoted.

Copies are byte-exact and content-addressed, so a duplicate artifact is detected by
`sha256` and stored once (`.inbox/.hashes`), never re-copied.

## Where the queue lives

```
<wiki_root>/.inbox/
  YYYY-MM-DD/
    <session8>-<turn8>.json     # the record (canonical path)
  <session8>-<turn8>.json       # hardlink alias for flat glob readers
  .hashes                       # sha256 <TAB> raw/artifacts/... index
  .capture.log                  # one line per capture failure; silent otherwise
  .stage/                       # transient input files, unlinked by capture.py
```

`<wiki_root>` is the same scope the `llm_wiki_*` tools resolve (project wiki when the
session cwd owns one, else `~/.hermes/llm-wiki`). Capture never initializes a wiki: if
the scope has no `.wiki.json` yet, the turn is simply not captured.

`.inbox/` is a dot directory, so the corpus rules skip it: the queue is never indexed,
never searched, never linted. Only `raw/artifacts/…` becomes corpus content.

## Record schema (`version: 1`)

```json
{
  "version": 1,
  "schema": "wiki-capture/v1",
  "id": "6f1c2ab9-9d0e4f31",
  "captured_at": "2026-12-01T18:04:11+00:00",
  "created_at": "2026-12-01T18:04:11+00:00",
  "session_id": "…", "turn_id": "…", "task_id": null,
  "platform": "cli", "model": "deepseek-v4.1-flash",
  "completed": true, "interrupted": false,
  "turn_exit_reason": "final_response", "status": "completed",
  "task": {"summary": "", "status": "completed"},
  "tools": [{"name": "write_file", "target": "/home/u/report.md", "ok": true}],
  "files_written": [{"path": "/home/u/report.md", "size": 4210,
                     "sha256": "…", "kind": "markdown", "action": "write"}],
  "files_touched": [{"path": "/home/u/report.md", "action": "write", "bytes": 4210}],
  "commands": [{"cmd": "python make.py --out /home/u/report.md", "ok": true, "exit": null, "summary": ""}],
  "decisions": [],
  "artifacts": [{"src": "/home/u/report.md",
                 "stored": "raw/artifacts/2026-12-01/report-4f2a9c11.md",
                 "path": "raw/artifacts/2026-12-01/report-4f2a9c11.md",
                 "bytes": 4210, "sha256": "…", "kind": "markdown", "dedup": false}],
  "notes": [],
  "day": "2026-12-01",
  "content_sha256": "…"
}
```

`version`/`captured_at`/`files_written` are layer 1's own keys; `schema`, `created_at`,
`files_touched` and `artifacts[].path` are the aliases layer 2 already validates. Both
sets describe the same record — keep them in sync when you change one.

## Properties

- **Idempotent.** The output path is derived from `(session_id, turn_id)`. If the file
  exists and its `content_sha256` matches the incoming record, capture exits 0 and
  writes nothing. A mismatch is left untouched and logged.
- **Bounded.** ≤ 50 files hashed, ≤ 20 MB copied, 200-char targets, 120 tool entries
  per turn, 2.5 s best-effort wait for the child. A typical turn costs a few ms.
- **Fail-open.** `capture.py` catches everything, appends one line to
  `.inbox/.capture.log` and exits 0. The hooks swallow every exception too.
- **No network, no model, stdlib only.** Runs under the plugin's runtime venv
  (`runtime_root/.venv/bin/python -E -s -B`), same as the other scripts.

## Disabling it

```yaml
# ~/.hermes/config.yaml
plugins:
  entries:
    llm-wiki:
      settings:
        capture: false
```

`hermes plugins config llm-wiki` edits the same key interactively (it shows as
"Capture finished turns into the Wiki inbox"). `capture: false` stops both hooks:
nothing is buffered, nothing is spawned. Records already in `.inbox/` are unaffected.
To pause layer 2 instead, leave capture on and stop running the curator — the queue
just grows.

## How layer 2 consumes it

`curate.py` reads `<root>/.inbox/*.json` (flat glob; the hardlink alias above keeps
that working while the canonical record stays in its dated folder), validates
`schema == "wiki-capture/v1"` and `created_at` against the day it is curating, renders
each record into a compact text block (`capture_id`, `task`, `status`, `files_touched`,
`commands`, `decisions`, `artifacts` with short text excerpts, `notes`) and hands the
blocks to the curator. Nothing is deleted on read: the dated file stays until the
operator rotates the inbox, which keeps a record of exactly what the evidence was.

### The single artifact contract (both layers)

| Rule | Layer 1 (`capture.py`) | Layer 2 (`curate.py`) |
|---|---|---|
| Location | copies to `<root>/raw/artifacts/<date>/<stem>-<sha8><ext>` | reads from the same tree, never from `.inbox/artifacts/` |
| Record field | `artifacts[].path` = root-relative `raw/artifacts/…` (`stored` is the same value) | resolves `path` against `--root`; an absolute path is accepted only while it resolves inside the root |
| Size | refuses to copy above `max_file_bytes` (default 5 MB) | never rejects the record for size; reads a bounded prefix: **4 KB per artifact, 8 KB per record** |
| Record size | bounded per turn (50 files, 120 tool entries, 200-char commands) | accepts a record up to **128 KB**; a larger one is skipped with a warning |
| Quoting | n/a | only text suffixes (`.md .txt .json .yaml .py .sh .diff .patch .log …`) are quoted; binaries are listed by path only |

A record is **evidence, not a decision**. Layer 2 may ignore it entirely; the inbox is
the only thing layer 1 guarantees.
