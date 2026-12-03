"""Fixture Hermes homes for the hermes-recall checkers: banks, wikis, Hermes projects and a stock
``state.db`` built through Hermes's own APIs inside the temporary HERMES_HOME; a fake ONNX runtime
for the embedders; a fake llm-wiki runtime for attachments."""

from __future__ import annotations

import hashlib
import json
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from rc_contract_harness import Env

MODELS = ("frida", "pplx-v1", "pplx-context")
SECRET = "sk-proj-abcdef1234567890abcdef1234567890XYZ"
COMPACTION_SUMMARY = ("## Goal\nmigrate the quokka billing ledger\n\n## Completed Actions\n- wombat report sent\n\n"
                      "## Next Step\nverify the platypus reconciliation job\n")


def write(path: Path, text: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    return path


def general_bank(env: Env) -> Path:
    """The bot's own bank, as the memory-bank plugin's ``resolve_bank`` finds it outside projects."""
    return env.hermes_home / ".memory-bank"


def wiki_init(root: Path) -> Path:
    write(root / ".wiki.json", json.dumps({"version": 1}) + "\n")
    write(root / "wiki" / "index.md", "# Wiki\n")
    (root / "raw" / "imports").mkdir(parents=True, exist_ok=True)
    return root


def shared_wiki(env: Env) -> Path:
    return wiki_init(env.hermes_home / "llm-wiki")


def project(env: Env, slug: str, folder_bank: bool = True) -> SimpleNamespace:
    """A Hermes project ``slug`` (stock projects.db) with its folder, bank and wiki. The bank is
    ``<folder>/.memory-bank``, or without ``folder_bank`` ``$HERMES_HOME/projects/<slug>/.memory-bank``."""
    from hermes_cli import projects_db
    folder = env.work / slug
    folder.mkdir(parents=True, exist_ok=True)
    bank = folder / ".memory-bank" if folder_bank else env.hermes_home / "projects" / slug / ".memory-bank"
    bank.mkdir(parents=True, exist_ok=True)
    with projects_db.connect_closing() as conn:
        projects_db.create_project(conn, name=slug, slug=slug, folders=[str(folder)])
    wiki = wiki_init(env.hermes_home / "projects" / slug / "llm-wiki")
    return SimpleNamespace(slug=slug, folder=folder, bank=bank, wiki=wiki)


def add_session(env: Env, session_id: str, messages: list[tuple[str, str]], *, cwd: str | None = None,
                summary: str | None = None, ended: bool = True) -> None:
    """A session in the stock ``state.db``; ``summary`` is stored as a compaction summary message."""
    from hermes_state import SessionDB
    db = SessionDB(db_path=env.hermes_home / "state.db")
    try:
        db.create_session(session_id, "cli", cwd=cwd)
        for role, text in messages:
            db.append_message(session_id, role, text)
        if summary is not None:
            db.append_message(session_id, "assistant", summary, _compressed_summary=True)
        if ended:
            db.end_session(session_id, "user_exit")
    finally:
        db.close()


def append_messages(env: Env, session_id: str, pairs: list[tuple[str, str]], summary: bool = False) -> None:
    """More messages on an existing session of the stock ``state.db`` (``summary``: compaction summaries)."""
    from hermes_state import SessionDB
    db = SessionDB(db_path=env.hermes_home / "state.db")
    try:
        for role, text in pairs:
            db.append_message(session_id, role, text, _compressed_summary=summary)
    finally:
        db.close()


# ── fake ONNX runtime ──────────────────────────────────────────────────────


class FakeOnnxSession:
    """Stands in for ``onnxruntime.InferenceSession``: last_hidden_state from the token ids."""

    opened: list[str] = []

    def __init__(self, path: Any, *args: Any, **kwargs: Any):
        self.path = str(path)
        self.hidden = 1536 if "frida" in self.path.lower() else 1024
        FakeOnnxSession.opened.append(self.path)

    def get_inputs(self) -> list:
        return [SimpleNamespace(name="input_ids"), SimpleNamespace(name="attention_mask")]

    def get_outputs(self) -> list:
        return [SimpleNamespace(name="last_hidden_state")]

    def run(self, output_names: Any, feed: dict) -> list:
        import numpy as np
        ids = np.asarray(feed["input_ids"], dtype=np.int64)
        out = np.zeros(ids.shape + (self.hidden,), dtype=np.float32)
        for b, row in enumerate(ids):
            for t, tok in enumerate(row):
                seed = int(hashlib.md5(str(int(tok)).encode()).hexdigest()[:8], 16)
                out[b, t, seed % self.hidden] = 1.0
        return [out]


def fake_models(env: Env, monkeypatch, words: list[str]) -> Path:
    """``$HERMES_HOME/recall/models/<name>/`` for every model, ONNX sessions faked."""
    import onnxruntime
    from tokenizers import Tokenizer, models, pre_tokenizers
    vocab = {"[UNK]": 0, "[PAD]": 1, "<pad>": 2, "</s>": 3, "search_query:": 4, "search_document:": 5}
    for word in sorted({w.lower() for w in words}):
        vocab.setdefault(word, len(vocab))
    root = env.hermes_home / "recall" / "models"
    for name in MODELS:
        tok = Tokenizer(models.WordLevel(vocab, unk_token="[UNK]"))
        tok.pre_tokenizer = pre_tokenizers.Whitespace()
        (root / name).mkdir(parents=True, exist_ok=True)
        tok.save(str(root / name / "tokenizer.json"))
        write(root / name / "model.onnx", b"fake-onnx")
        if name == "frida":  # reference rc_ref_embed pools frida by mean (AGR-066)
            write(root / name / "1_Pooling" / "config.json", json.dumps({"pooling_mode_mean_tokens": True}))
    FakeOnnxSession.opened = []
    monkeypatch.setattr(onnxruntime, "InferenceSession", FakeOnnxSession)
    return root


# ── fake llm-wiki runtime ──────────────────────────────────────────────────

_WIKI_CLI = r"""#!/bin/sh
PATH=/usr/bin:/bin; export PATH
# fake llm-wiki CLI: <python> [flags] scripts/wiki.py <command> --root R [args]
while [ $# -gt 0 ]; do case "$1" in -*) shift ;; *wiki.py) shift; break ;; *) break ;; esac; done
cmd="$1"; shift; root=""
if [ "$1" = "--root" ]; then root="$2"; shift 2; fi
echo "$cmd|$root|$*" >> "$(dirname "$0")/../calls.log"
case "$cmd" in
  ingest) mkdir -p "$root/raw/imports" "$root/wiki/sources"; for a in "$@"; do case "$a" in -*) ;; *)
            if [ -f "$a" ]; then n=$(basename "$a"); cp "$a" "$root/raw/imports/$n";
            printf -- '---\nstatus: unreviewed\n---\n# %s\n' "$n" > "$root/wiki/sources/$n.md"; fi ;; esac; done ;;
  convert) for f in "$root"/raw/imports/*.pdf; do [ -f "$f" ] && printf '# converted\n' > "$f.md"; done ;;
esac
echo '{"ok": true}'
"""


def wiki_runtime(env: Env) -> Path:
    """A llm-wiki runtime root (``.venv/bin/python`` + ``scripts/wiki.py``) whose CLI logs its calls."""
    root = env.root / "wiki-runtime"
    for rel in (".venv/bin/python", "scripts/wiki.py"):
        path = write(root / rel, _WIKI_CLI)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return root


def wiki_calls(runtime: Path) -> list[str]:
    log = runtime / ".venv" / "calls.log"
    alt = runtime / "calls.log"
    return [line for p in (log, alt) if p.exists() for line in p.read_text().splitlines()]
