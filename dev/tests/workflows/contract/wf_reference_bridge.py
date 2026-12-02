"""Reference plugin (test double): one runner process per run and its JSON-lines bridge, with the
skip/stop controls and the idle stop. Never imported by product code."""

from __future__ import annotations

import contextlib
import json
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

IDLE_SECONDS = 30 * 60
ACTIVE: dict[str, "Drive"] = {}
HOST_KEYS = ("label", "prompt", "model", "effort", "agentType", "schema", "isolation", "gate", "cwd")


class Drive:
    """Runs one request through ``<root>/runner/main.mjs`` and serves its bridge calls from ``host``."""

    def __init__(self, root: Path, host: Any, request: dict, broken: frozenset,
                 on_event: Callable[[dict], None] = lambda e: None,
                 on_journal: Callable[[dict], None] = lambda e: None):
        self.root, self.host, self.request, self.broken = root, host, request, broken
        self.on_event, self.on_journal = on_event, on_journal
        self.proc: subprocess.Popen | None = None
        self.stopped: str | None = None
        self.final: dict | None = None
        self.notes: list[str] = []
        self.labels: dict[str, str] = {}
        self.inflight: dict[int, tuple[int, str]] = {}
        self.answered: set[int] = set()
        self.lock = threading.Lock()

    # ── controls ──
    def stop(self, reason: str = "stopped by the user") -> None:
        self.stopped = reason

    def skip(self, label: str) -> bool:
        with self.lock:
            hits = [(i, rid) for i, (rid, lbl) in self.inflight.items() if lbl == label]
        for index, rid in hits:
            self._reply(rid, {"ok": False, "skipped": True, "error": "skipped by the user"}, index)
        return bool(hits)

    # ── the loop ──
    def run(self) -> dict:
        self.proc = subprocess.Popen(["node", str(self.root / "runner" / "main.mjs")], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
        lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, args=(lines,), daemon=True).start()
        self._send(self.request)
        try:
            return self._loop(lines)
        finally:
            with self.lock, contextlib.suppress(OSError):
                self.proc.stdin.close()

    def _loop(self, lines: queue.Queue) -> dict:
        last = time.monotonic()
        while True:
            if not self.stopped and "REQ-031" not in self.broken and time.monotonic() - last > IDLE_SECONDS:
                self.stopped = "idle: no agent call for 30 minutes, runner stopped"
            if self.stopped:
                self.proc.kill()
                self.proc.wait()
                return {"status": "stopped", "error": self.stopped}
            try:
                line = lines.get(timeout=0.05)
            except queue.Empty:
                continue
            if line is None:
                self.proc.wait()
                return self.final or {"status": "failed", "error": "the runner exited without a result"}
            msg = json.loads(line)
            op = msg.get("op")
            if op in ("spawn", "resume"):
                last = time.monotonic()
            if op in ("spawn", "resume", "gate", "load"):
                threading.Thread(target=self._serve, args=(msg,), daemon=True).start()
            elif op == "progress":
                self.on_event(msg["event"])
            elif op == "journal":
                self.on_journal(msg["entry"])
            elif op == "done":
                self.final = msg

    def _read(self, lines: queue.Queue) -> None:
        with self.proc.stdout:
            for line in self.proc.stdout:
                lines.put(line)
        lines.put(None)

    def _send(self, obj: dict) -> None:
        with self.lock:
            try:
                self.proc.stdin.write(json.dumps(obj) + "\n")
                self.proc.stdin.flush()
            except (BrokenPipeError, ValueError, OSError):
                pass

    def _reply(self, rid: int, result: dict, index: int | None = None) -> None:
        with self.lock:
            if rid in self.answered:
                return
            self.answered.add(rid)
            if index is not None:
                self.inflight.pop(index, None)
        self._send({"id": rid, "ok": True, "result": result})

    def _serve(self, msg: dict) -> None:
        op, rid, index = msg["op"], msg["id"], msg.get("index")
        try:
            if op == "spawn":
                req = {k: msg["req"].get(k) for k in HOST_KEYS}
                with self.lock:
                    self.labels[req["label"]] = "wf-agent-%d" % index
                    self.inflight[index] = (rid, req["label"])
                result = self.host.spawn(req)
                if result.get("branch"):
                    self.notes.append("agent %s: changes kept on branch %s" % (req["label"], result["branch"]))
            elif op == "resume":
                result = self.host.resume(self.labels.get(msg["label"], msg["label"]), msg["prompt"])
            elif op == "gate":
                result = self.host.gate(msg["command"], None)
            else:
                result = self.host.load(msg["ref"])
        except Exception as exc:  # noqa: BLE001 - a host failure is that agent's error
            result = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
        self._reply(rid, result, index)
