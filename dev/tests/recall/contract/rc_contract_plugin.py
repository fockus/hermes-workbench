"""Plugin-side drivers of the hermes-recall checkers: a recording PluginContext (stock subset), a fake
recall service that records every request, and the hook/tool surface of the loaded plugin."""

from __future__ import annotations

import inspect
import itertools
import json
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

from rc_contract_harness import Env, require

SUMMARY_TEXT = "Session summary: the team chose exponential backoff for retries."


def stock_redact(text: str, force: bool = False) -> str:
    """Hermes's own ``ctx.redact_text``: honours ``security.redact_secrets`` unless ``force``."""
    from agent.redact import redact_sensitive_text
    return redact_sensitive_text(text, force=force, file_read=True, secret_file=True, redact_url_credentials=True)


class FakeLlm:
    def __init__(self):
        self.calls: list[dict] = []

    def complete(self, messages: list, **kw: Any) -> SimpleNamespace:
        self.calls.append({"messages": messages, **kw})
        return SimpleNamespace(text=SUMMARY_TEXT, provider="fake", model="fake-aux", agent_id="", usage=None, audit={})


class RecordingContext:
    """The PluginContext subset a plugin registers through, recorded instead of installed."""

    def __init__(self, settings: dict, cwd: str):
        self.plugin_id, self.profile_name = "recall", "default"
        self.settings, self.cwd = dict(settings), cwd
        self.hooks: dict[str, list] = {}
        self.tools: dict[str, SimpleNamespace] = {}
        self.sections: dict[str, SimpleNamespace] = {}
        self.commands: dict[str, Callable] = {}
        self.cli: dict[str, SimpleNamespace] = {}
        self.injected: list = []
        self.aux_tasks: dict[str, dict] = {}
        self.llm = FakeLlm()

    def get_config(self, key: str, default: Any = None) -> Any:
        return self.settings.get(key, default)

    def has_plugin(self, plugin_id: str) -> bool:
        return False

    def session_cwd(self) -> str:
        return self.cwd

    def on_unload(self, callback: Callable) -> None:
        return None

    def redact_text(self, text: str, *, force: bool = False) -> str:
        return stock_redact(text, force)

    def register_auxiliary_task(self, key: str, *, display_name: str, description: str, defaults: dict | None = None,
                                inherit_from: str | None = None) -> None:
        from hermes_cli.plugins_aux_tasks import build_auxiliary_task_entry
        self.aux_tasks[key] = build_auxiliary_task_entry("recall", "recall", key, display_name=display_name,
                                                         description=description, defaults=defaults,
                                                         inherit_from=inherit_from, registered=self.aux_tasks)

    def register_hook(self, hook_name: str, callback: Callable, **_: Any) -> None:
        self.hooks.setdefault(hook_name, []).append(callback)

    def register_tool(self, name: str, toolset: str, schema: dict, handler: Callable, **kw: Any) -> None:
        self.tools[name] = SimpleNamespace(name=name, toolset=toolset, schema=schema, handler=handler, **kw)

    def register_system_prompt_section(self, id: str, content: Any, *, position: str = "after_memory",
                                       max_chars: int = 8000) -> None:
        self.sections[id] = SimpleNamespace(content=content, position=position, max_chars=max_chars)

    def register_command(self, name: str, handler: Callable, description: str = "", **_: Any) -> None:
        self.commands[name.lstrip("/")] = handler

    def register_cli_command(self, name: str, help: str, setup_fn: Callable, handler_fn=None, **_: Any):
        self.cli[name] = SimpleNamespace(setup_fn=setup_fn, handler_fn=handler_fn)

    def inject_message(self, content: str, role: str = "user", **kw: Any) -> bool:
        self.injected.append(content)
        return True


def default_hits(n: int = 8) -> list[dict]:
    return [{"source": "memory_bank", "ref": "notes/topic-%s.md" % chr(97 + i), "lines": [1, 4],
             "scope": "project:shop", "fragment": "fragment %s about retries" % chr(97 + i),
             "score": 1.0 / (i + 1), "channels": ["bm25", "dense"]} for i in range(n)]


class FakeService:
    """Records ``(method, path, query, body)``; answers per design § Contract. ``delay`` holds an
    endpoint (by path prefix) for that many seconds; ``status`` forces an error code."""

    def __init__(self, hits: list[dict] | None = None):
        self.requests: list[dict] = []
        self.hits = default_hits() if hits is None else hits
        self.delay: dict[str, float] = {}
        self.status: int | None = None
        self.status_body: dict = {"model": "fake", "loaded": False, "indexes": []}
        self.embedding: Callable[[str], list] = lambda _query: [1.0] + [0.0] * 7
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                return None

            def _serve(self):
                parts = urlsplit(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(length) or b"null")
                except ValueError:
                    body = None
                fake.requests.append({"method": self.command, "path": parts.path, "query": parts.query, "body": body})
                for prefix, seconds in fake.delay.items():
                    if parts.path.startswith(prefix):
                        time.sleep(seconds)
                code, out = fake.answer(self.command, parts.path, body)
                raw = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_DELETE = _serve

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]

    def answer(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        if self.status:
            return self.status, {"error": "recall_unavailable"}
        wanted = ("POST" if path == "/v1/search" or path.startswith("/v1/index/")
                  else "DELETE" if path.startswith("/v1/sessions/") else "GET")
        if method != wanted:
            return 405, {"error": "method not allowed"}
        if path == "/v1/search":
            if isinstance(body, dict) and body.get("embed_only"):
                if body.get("k") != 0:
                    return 400, {"error": "embed_only needs k=0"}
                return 200, {"hits": [], "embedding": self.embedding(str(body.get("query") or "")), "model": "fake",
                             "degraded": False}
            return 200, {"hits": self.hits, "model": "fake", "degraded": False}
        if path.startswith("/v1/index/"):
            return 202, {"queued": 1}
        if method == "DELETE":
            return 200, {"removed": 1}
        return (200, self.status_body) if path == "/v1/status" else (404, {"error": "not found"})

    def searches(self) -> list[dict]:
        """Recall searches (not the embedding lookups of the topic-shift check)."""
        return [r for r in self.requests if r["method"] == "POST" and r["path"] == "/v1/search"
                and not (r["body"] or {}).get("embed_only")]

    def posts(self, path: str) -> list[dict]:
        return [r for r in self.requests if r["method"] == "POST" and r["path"] == path]


class Surface:
    """Hook driver; per session it keeps the conversation so far and the current ``turn_id``."""

    def __init__(self, ctx: RecordingContext, req: str):
        self.ctx, self.req = ctx, req
        self.n = itertools.count(1)
        self.history: dict[str, list] = {}
        self.turn_ids: dict[str, str] = {}
        self.blocked: list = []

    def fire(self, hook: str, **payload: Any) -> list:
        out = []
        for cb in self.ctx.hooks.get(hook, []):
            result = cb(**_narrow(cb, payload))
            if result is not None:
                out.append(result)
        return out

    def turn(self, session_id: str, text: str, first: bool = False, history: list | None = None) -> str:
        """One ``pre_llm_call``: the context it injected (returned or via ``inject_message``)."""
        before = len(self.ctx.injected)
        turn_id = self.turn_ids[session_id] = "u%d" % next(self.n)
        past = self.history.setdefault(session_id, []) if history is None else history
        results = self.fire("pre_llm_call", session_id=session_id, task_id="t", turn_id=turn_id, user_message=text,
                            conversation_history=list(past), is_first_turn=first, model="m",
                            platform="cli", parent_session_id="", sender_id="")
        self.blocked += [x for x in results if isinstance(x, dict) and x.get("action") == "block"]
        parts = [str(r["context"]) if isinstance(r, dict) and r.get("context") else r
                 for r in results if isinstance(r, str) or (isinstance(r, dict) and r.get("context"))]
        return "\n".join([*parts, *self.ctx.injected[before:]])

    def reply(self, session_id: str, text: str, answer: str) -> list:
        turn_id = self.turn_ids.get(session_id) or "u%d" % next(self.n)
        past = self.history.setdefault(session_id, [])
        past += [{"role": "user", "content": text}, {"role": "assistant", "content": answer}]
        return self.fire("post_llm_call", session_id=session_id, task_id="t", turn_id=turn_id, user_message=text,
                         assistant_response=answer, conversation_history=list(past), model="m", platform="cli")

    def tool(self, name: str = "recall_search") -> Callable[[dict], str]:
        entry = self.ctx.tools.get(name)
        require(self.req, entry is not None and callable(entry.handler), "no `%s` tool is registered" % name)
        return lambda args: entry.handler(args, **_narrow(entry.handler, {"task_id": "t", "session_id": "s"}))


def _narrow(cb: Callable, payload: dict) -> dict:
    """Hermes passes **kwargs callbacks everything and narrow ones only what they declare."""
    params = inspect.signature(cb).parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(payload)
    return {k: v for k, v in payload.items() if k in params}


@contextmanager
def loaded(product: Any, env: Env, cwd: Any = None, fake: FakeService | None = None,
           **settings: Any) -> Iterator[tuple[Surface, FakeService]]:
    """The plugin registered against a fake service (``service_url``), session cwd ``cwd``."""
    fake = fake or FakeService()
    env.ports.add(fake.server.server_address[1])
    thread = threading.Thread(target=fake.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        ctx = RecordingContext({"service_url": fake.url, **settings}, str(cwd or env.work))
        product.plugin().register(ctx)
        yield Surface(ctx, product.req), fake
    finally:
        fake.server.shutdown()
        fake.server.server_close()
        thread.join(5)
