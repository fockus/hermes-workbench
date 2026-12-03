"""Fakes of the hermes-recall plugin tests: a recall service on 127.0.0.1 that records every request, and a
small Hermes plugin context that records what the plugin registers."""

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import urlsplit

SECRET = "sk-proj-abcdef1234567890abcdef1234567890XYZ"


def make_projects_db(home, slug, folder):
    """``home/projects.db`` with one Hermes project (the columns the plugin reads of the stock schema)."""
    db = sqlite3.connect(home / "projects.db")
    db.executescript(
        "CREATE TABLE projects (id TEXT PRIMARY KEY, slug TEXT, archived INTEGER DEFAULT 0);"
        "CREATE TABLE project_folders (project_id TEXT, path TEXT, is_primary INTEGER DEFAULT 0);")
    db.execute("INSERT INTO projects (id, slug) VALUES ('p1', ?)", (slug,))
    db.execute("INSERT INTO project_folders (project_id, path) VALUES ('p1', ?)", (str(folder),))
    db.commit()
    db.close()


def hits(n=3):
    return [{"source": "memory_bank", "ref": "notes/topic-%s.md" % chr(97 + i), "lines": [1, 4],
             "scope": "project:shop", "fragment": "fragment %s about retries" % chr(97 + i),
             "score": 1.0 / (i + 1), "channels": ["bm25", "dense"]} for i in range(n)]


class FakeService:
    """``reply`` forces ``(status, body)``; ``delay`` holds every answer; ``raw`` is sent verbatim; ``declared``
    is a Content-Length longer than ``raw`` (a body cut short)."""

    def __init__(self):
        self.requests, self.hits, self.delay, self.reply, self.raw = [], hits(), 0.0, None, None
        self.declared = None
        self.status = {"model": "fake", "loaded": False, "rebuild": {"state": "idle"}, "indexes": [], "eval": {}}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                return None

            def _serve(self):
                parts = urlsplit(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"null")
                fake.requests.append({"method": self.command, "path": parts.path, "query": parts.query, "body": body,
                                      "type": self.headers.get("Content-Type")})
                time.sleep(fake.delay)
                code, out = fake.reply or fake.answer(self.command, parts.path)
                raw = fake.raw if fake.raw is not None else json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(fake.declared or len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_DELETE = _serve

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]

    def answer(self, method, path):
        if path == "/v1/search":
            return 200, {"hits": self.hits, "model": "fake", "degraded": False}
        if path == "/v1/index/turn":
            return 202, {"queued": 2}
        if method == "DELETE":
            return 200, {"removed": 3}
        return 200, self.status

    def posts(self, path):
        return [r for r in self.requests if r["method"] == "POST" and r["path"] == path]


@contextmanager
def serving(fake=None):
    fake = fake or FakeService()
    thread = threading.Thread(target=fake.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield fake
    finally:
        fake.server.shutdown()
        fake.server.server_close()
        thread.join(5)


class FakeCtx:
    """The PluginContext subset the plugin registers through. ``redact_text`` masks the planted secret only when
    ``force`` is set, like Hermes with ``security.redact_secrets: false``."""

    def __init__(self, url, cwd, profile="default", **settings):
        self.settings, self.cwd, self.profile_name = {"service_url": url, **settings}, str(cwd), profile
        self.tools, self.hooks, self.sections, self.commands = {}, {}, {}, {}

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def session_cwd(self):
        return self.cwd

    def redact_text(self, text, *, force=False):
        return text.replace(SECRET, "[REDACTED]") if force else text

    def register_tool(self, name, toolset, schema, handler, **_kw):
        self.tools[name] = SimpleNamespace(toolset=toolset, schema=schema, handler=handler)

    def register_hook(self, hook_name, callback, **_kw):
        self.hooks.setdefault(hook_name, []).append(callback)

    def register_system_prompt_section(self, id, content, *, position="after_memory", max_chars=4000):
        self.sections[id] = SimpleNamespace(content=content, max_chars=max_chars)

    def register_command(self, name, handler, description="", **_kw):
        self.commands[name] = handler
