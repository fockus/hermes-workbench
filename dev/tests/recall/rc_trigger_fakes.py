"""Fakes of the hermes-recall trigger, summary and attachment tests: a scripted embedding client, a Hermes
plugin context with ``ctx.llm`` / ``inject_message`` / auxiliary tasks, and a fake llm-wiki runtime."""

import stat
import time
from types import SimpleNamespace

import pytest
from rc_plugin_fakes import FakeCtx

from recall.plugin import register
from recall.plugin.client import Client, Unavailable

COMPACTION = ("## Goal\nmigrate the quokka billing ledger\n\n## Completed Actions\n- wombat report sent\n\n"
              "## Next Step\nverify the platypus reconciliation job\n")
LONG = "давай ещё раз пройдёмся по корзине и оплате в магазине"  # 9 words, no memory marker


def eventually(fn, timeout=5.0):
    deadline = time.perf_counter() + timeout
    while not (value := fn()) and time.perf_counter() < deadline:
        time.sleep(0.05)
    return value


def fire(ctx, hook, **payload):
    return [cb(**payload) for cb in ctx.hooks[hook]]


def service_ready(url):
    try:
        return bool(Client(url).status())
    except Unavailable:  # the service answers 503 until its start-up catch-up is done
        return False


def hits_of(url, query):
    """Hits of a general-scope search on the service at ``url``; [] while it answers 503."""
    try:
        return Client(url).search("default", {"kind": "general", "project_id": None}, query, 8, False).get("hits", [])
    except Unavailable:
        return []


class ScriptedClient:
    """Stands for ``plugin.client.Client.embed``: ``vector(text)`` answers; ``error`` is raised at once; ``delay``
    holds each call like a slow service, so a call longer than its ``timeout`` raises ``Unavailable``."""

    def __init__(self, vector=lambda _text: [1.0, 0.0], delay=0.0, error=None):
        self.vector, self.delay, self.error, self.calls = vector, delay, error, []

    def embed(self, profile, query, timeout=None):
        self.calls.append(query)
        if self.error:
            raise self.error
        if self.delay:
            wait = self.delay if timeout is None else min(self.delay, timeout)
            time.sleep(wait)
            if wait < self.delay:
                raise Unavailable("timed out")
        return self.vector(query)


def _host_llm():
    """A Hermes ``PluginLlm`` (its fallback ladder is what the summary route check inspects); ``LlmCtx`` swaps
    its ``complete`` for a recording fake."""
    from agent.plugin_llm import PluginLlm

    llm = PluginLlm(plugin_id="recall")
    llm.calls = []
    return llm


class LlmCtx(FakeCtx):
    """``FakeCtx`` plus the rest of the context the summary and compaction paths use."""

    def __init__(self, url, cwd, answer="Summary: the team chose exponential backoff.", **settings):
        super().__init__(url, cwd, **settings)
        self.injected, self.aux_tasks, self.answer, self.inject_ok = [], {}, answer, True
        self.llm = _host_llm()
        self.llm.complete = self._complete

    def _complete(self, messages, **kw):
        self.llm.calls.append({"messages": messages, **kw})
        return SimpleNamespace(text=self.answer)

    def register_auxiliary_task(self, key, *, display_name, description, defaults=None, inherit_from=None):
        from hermes_cli.plugins_aux_tasks import build_auxiliary_task_entry
        self.aux_tasks[key] = build_auxiliary_task_entry("recall", "recall", key, display_name=display_name,
                                                         description=description, defaults=defaults,
                                                         inherit_from=inherit_from, registered=self.aux_tasks)

    def inject_message(self, content, role="user", **_kw):
        self.injected.append(content)
        return self.inject_ok  # False as Hermes answers while gateway injection is disabled


_WIKI_CLI = """#!/bin/sh
# fake llm-wiki CLI: <python> scripts/wiki.py <command> --root R [args]; logs one line per call
case "$1" in *wiki.py) shift ;; esac
cmd="$1"; shift; root=""
[ "$1" = "--root" ] && { root="$2"; shift 2; }
echo "$cmd|$root|$*" >> "$(dirname "$0")/../calls.log"
[ -e "$(dirname "$0")/../fail" ] && exit 3
mkdir -p "$root/raw/imports"
case "$cmd" in
  ingest) for a in "$@"; do [ -f "$a" ] && cp "$a" "$root/raw/imports/$(basename "$a")"; done ;;
  convert) for f in "$root"/raw/imports/*.pdf; do [ -f "$f" ] && printf '# converted\\n' > "$f.md"; done ;;
esac
"""


def wiki_runtime(root):
    """A llm-wiki runtime root (``.venv/bin/python`` + ``scripts/wiki.py``) whose CLI logs its calls."""
    for rel in (".venv/bin/python", "scripts/wiki.py"):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_WIKI_CLI)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return root


def break_runtime(runtime):
    """From now on the fake CLI logs its call and exits non-zero."""
    (runtime / ".venv" / "fail").write_text("")


def wiki_calls(runtime):
    log = runtime / ".venv" / "calls.log"
    return log.read_text().splitlines() if log.exists() else []


@pytest.fixture
def work(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    (tmp_path / "work").mkdir()
    return tmp_path / "work"


def registered(url, cwd):
    ctx = LlmCtx(url, cwd)
    register(ctx)
    return ctx


def turn(ctx, session, text, first=False, history=()):
    (out,) = [cb(session_id=session, user_message=text, is_first_turn=first, conversation_history=list(history))
              for cb in ctx.hooks["pre_llm_call"]]
    return out
