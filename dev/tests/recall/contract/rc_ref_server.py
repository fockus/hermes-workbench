"""Reference recall HTTP service (never the product): design § Contract endpoints on a stdlib
``ThreadingHTTPServer``; 503 ``recall_unavailable`` until the start-up catch-up is done."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from rc_ref_engine import Engine
from rc_ref_search import search

PROFILE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


class _Handler(BaseHTTPRequestHandler):
    server: "RecallServer"

    def log_message(self, *_a):
        return None

    def _send(self, code: int, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        data = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(data, dict) or not PROFILE.fullmatch(str(data.get("profile", ""))):
            raise ValueError("a JSON object with a valid profile is required")
        return data

    def _route(self, method: str) -> None:
        engine = self.server.engine
        if not engine.ready:
            return self._send(503, {"error": "recall_unavailable"})
        parts = urlsplit(self.path)
        try:
            if method == "GET" and parts.path == "/v1/status":
                return self._send(200, engine.status())
            if method == "DELETE" and parts.path.startswith("/v1/sessions/"):
                profile = (parse_qs(parts.query).get("profile") or ["default"])[0]
                if not PROFILE.fullmatch(profile):
                    raise ValueError("invalid profile")
                return self._send(200, {"removed": engine.delete_session(profile, parts.path.rsplit("/", 1)[1])})
            body = self._body() if method == "POST" else {}
            engine.idle_check()
            if parts.path == "/v1/search":
                if int(body.get("k") or 0) > 20:
                    raise ValueError("k must be <= 20")
                return self._send(200, search(engine, body))
            if parts.path == "/v1/index/turn":
                n = engine.index_turn(body["profile"], str(body["session_id"]), body.get("project_id"),
                                      list(body.get("messages") or []))
                return self._send(202, {"queued": n})
            kinds = {"/v1/index/session-end": "session_summary", "/v1/index/compaction": "compaction"}
            if parts.path in kinds:
                engine.summary(body["profile"], kinds[parts.path], str(body["session_id"]), str(body["summary"]))
                return self._send(202, {"queued": 1})
        except (ValueError, KeyError, TypeError) as exc:
            return self._send(400, {"error": str(exc)})
        return self._send(404, {"error": "not found"})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_DELETE(self):
        self._route("DELETE")


class RecallServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, engine: Engine):
        super().__init__(address, _Handler)
        self.engine = engine
        threading.Thread(target=self._start, daemon=True).start()

    def _start(self) -> None:
        try:
            self.engine.start()
        except sqlite3.ProgrammingError:  # closed while still starting
            return

    def server_close(self) -> None:
        super().server_close()
        self.engine.close()


def create_server(home: Path, *, port: int = 0, embedder=None, reranker=None, V: set = frozenset()) -> RecallServer:
    server = RecallServer(("127.0.0.1", port), Engine(home, embedder, reranker, set(V)))
    if "REQ-018" in V:  # claims an all-interfaces bind without opening one
        server.server_address = ("0.0.0.0", server.server_address[1])
    return server
