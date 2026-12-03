"""A local OpenAI-compatible chat endpoint: the main-model boundary of an in-process Hermes ``AIAgent``.

``FakeProvider(policy)`` serves ``/v1/chat/completions`` on 127.0.0.1; ``policy(messages)`` returns the
assistant message dict for each request (``content`` and/or ``tool_calls``). Requests are recorded in
``provider.requests``. Usage reports ``len(json)/4`` prompt tokens of the messages (and of the tool
schemas with ``count_tools``, as a real provider bills them) so compaction triggers see the growing
context. No network leaves the machine.
"""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def tool_call(call_id, name, arguments):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


CODE = re.compile(r"CODE: ([A-Z0-9-]+)")


_NAME = re.compile(r"part\d\.log|settings\.ini")


def scripted_reader(burst=False):
    """Reads every file the task names, the prompt's and each log's ``NEXT:`` file, then writes the codes
    (and port) it can still see; one read per call, or with ``burst`` every known unread file in one call
    (the parallel burst a real model sends)."""
    state = {"read": []}

    def policy(messages):
        users = [str(m.get("content")) for m in messages if m.get("role") == "user"]
        if not users:  # a side request of the host (context-length probe), not a task turn
            return {"content": "ok"}
        prompt = state.setdefault("prompt", users[0])  # later turns may open with a compaction summary
        workdir = re.search(r"(/\S+?/cq-task-[^/\s,]+)", prompt).group(1)
        seen = "\n".join(str(m.get("content") or "") for m in messages)
        known = _NAME.findall(prompt) + re.findall(r"NEXT: (part\d\.log)", seen)
        unread = [n for n in dict.fromkeys(known) if n not in state["read"]][:None if burst else 1]
        if unread:
            state["read"] += unread
            return {"tool_calls": [tool_call("r%d" % (len(state["read"]) - len(unread) + i), "read_file",
                                             {"path": "%s/%s" % (workdir, name)}) for i, name in enumerate(unread)]}
        if not state.get("written"):
            state["written"] = True
            lines = list(dict.fromkeys(CODE.findall(seen)))
            port = re.search(r"port=(\d+)", seen)
            if "port" in prompt and port:
                lines.insert(0, "port=%s" % port.group(1))
            target = re.search(r"write (\S+\.txt)", prompt).group(1)
            return {"tool_calls": [tool_call("w", "write_file", {"path": target, "content": "\n".join(lines) + "\n"})]}
        return {"content": "done"}

    return policy


class FakeProvider:
    def __init__(self, policy, count_tools=False):
        self.policy, self.requests = policy, []
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
                provider.requests.append(req)
                message = {"role": "assistant", "content": "", **provider.policy(req.get("messages") or [])}
                finish = "tool_calls" if message.get("tool_calls") else "stop"
                billed = [req.get("messages")] + ([req.get("tools")] if count_tools else [])
                usage = {"prompt_tokens": len(json.dumps(billed)) // 4, "completion_tokens": 10}
                usage["total_tokens"] = usage["prompt_tokens"] + 10
                if req.get("stream") is True:
                    self._stream(message, finish, usage)
                else:
                    self._send({"id": "m", "object": "chat.completion", "model": req.get("model"), "usage": usage,
                                "choices": [{"index": 0, "message": message, "finish_reason": finish}]})

            def _send(self, body):
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _stream(self, message, finish, usage):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                delta = dict(message)
                if delta.get("tool_calls"):
                    delta["tool_calls"] = [dict(c, index=i) for i, c in enumerate(delta["tool_calls"])]
                for chunk in ({"delta": delta, "finish_reason": None}, {"delta": {}, "finish_reason": finish}):
                    body = {"id": "m", "object": "chat.completion.chunk", "choices": [dict(chunk, index=0)]}
                    self.wfile.write(("data: %s\n\n" % json.dumps(body)).encode())
                self.wfile.write(("data: %s\n\n" % json.dumps({"id": "m", "choices": [], "usage": usage})).encode())
                self.wfile.write(b"data: [DONE]\n\n")

            def log_message(self, *args, **kwargs):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = "http://127.0.0.1:%d/v1" % self._server.server_address[1]

    def __enter__(self):
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()

    def agent_kwargs(self):
        """The ``AIAgent`` route to this endpoint."""
        return {"base_url": self.base_url, "api_key": "test-key", "provider": "openai-compat", "model": "test-model"}
