"""Shared world of the gate-command tests: the applied Hermes config (compression, judge and main model on
the AGR-059 route), a real ``state.db`` of evaluation sessions, the fake model behind ``call_llm`` and the fake
judge client the pinned judge route resolves to (``judged``), and below the resolver a fake Codex transport
(``codex_transport``) with compressor tagging (``tagged``)."""
import contextlib
import json
from types import SimpleNamespace

import cq_contract as cq
import pytest

from compaction.eval import live, probes, run
from compaction.plugin import engine

CATEGORIES = probes.CATEGORIES
JUDGE_ROUTE = {"provider": "openai-codex", "model": "gpt-6-luna"}  # AGR-059: the gate's only route


def applied_config():
    config = {}
    for path, value in engine.APPLIED_CONFIG:
        node = config
        for key in path[:-1]:
            node = node.setdefault(key, {})
        node[path[-1]] = value
    config["auxiliary"]["compression"] = dict(JUDGE_ROUTE)
    config["auxiliary"][run.JUDGE_TASK] = dict(JUDGE_ROUTE)
    config["model"] = {"provider": JUDGE_ROUTE["provider"], "default": JUDGE_ROUTE["model"]}
    return config


@contextlib.contextmanager
def judged(responder):
    """The judge's pinned client (``resolve_provider_client``) as a fake Codex client on the registry endpoint
    (shaped like Hermes's ``CodexAuxiliaryClient``: ``chat.completions`` and ``base_url``, no ``with_options``):
    ``responder(n, {"task": JUDGE_TASK, "model": ..., "messages": ...})`` answers each request; yields them."""
    import agent.auxiliary_client as aux
    from hermes_cli.auth import PROVIDER_REGISTRY

    asked = []

    def create(**kwargs):
        asked.append(dict(kwargs, task=run.JUDGE_TASK))
        return responder(len(asked), asked[-1])

    client = SimpleNamespace(base_url=PROVIDER_REGISTRY[JUDGE_ROUTE["provider"]].inference_base_url + "/",
                             chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    saved = aux.resolve_provider_client
    aux.resolve_provider_client = lambda provider, model=None, **kw: (
        (client, model) if (provider, model) == (JUDGE_ROUTE["provider"], JUDGE_ROUTE["model"]) else (None, None))
    try:
        yield asked
    finally:
        aux.resolve_provider_client = saved


def local_route(monkeypatch, provider):
    """The gate's egress tripwire lets the scripted tasks reach a local fake main model (``FakeProvider``) too."""
    approved = live.approved_endpoints()
    monkeypatch.setattr(live, "approved_endpoints", lambda: {**approved, provider.base_url: "test-model"})


@pytest.fixture
def state_db(tmp_path):
    """12 sessions in a real Hermes state.db: 10 long ones, 2 too short to evaluate."""
    from hermes_state import SessionDB

    db = SessionDB(tmp_path / "state.db")
    for s in range(12):
        sid = "sess-%02d" % s
        db.create_session(sid, "cli")
        db.append_message(sid, "user", "GOAL: port module %d; constraint: no new deps" % s)
        for i in range(30 if s < 10 else 2):
            cid = "%s-c%d" % (sid, i)
            db.append_message(sid, "assistant", "", tool_calls=[{"id": cid, "type": "function", "function": {
                "name": "write_file", "arguments": json.dumps({"path": "src/m%d_%d.py" % (s, i), "content": "x"})}}])
            db.append_message(sid, "tool", ("written %d " % i) * 900, tool_call_id=cid, tool_name="write_file")
            db.append_message(sid, "user", "keep going %d" % i)
            db.append_message(sid, "assistant", "done %d" % i)
    db.close()
    return tmp_path / "state.db"



def model(engine_summary):
    """The fake model: summaries for compaction, probe answers as JSON, and a judge that agrees."""
    def respond(n, kwargs):
        prompt = cq.prompt_text(kwargs)
        if kwargs.get("task") == "compression":
            return cq.llm_response(engine_summary)
        if "JSON" in prompt:
            return cq.llm_response(json.dumps({c: "port the module; " + prompt[-200:] for c in CATEGORIES}))
        return cq.llm_response("YES")
    return respond


def tagged(make, name, active):
    """``make``'s compressor, its ``compress`` marked ``name`` in ``active`` while it runs."""
    def made():
        compressor = make()
        compress = compressor.compress

        def marked(*args, **kwargs):
            active.append(name)
            try:
                return compress(*args, **kwargs)
            finally:
                active.pop()
        compressor.compress = marked
        return compressor
    return made


@contextlib.contextmanager
def codex_transport(reply):
    """The HTTP transport as a Codex Responses endpoint, inside ``offline()``: records (host, model) and
    streams ``reply(body)`` as the one output message."""
    import httpx
    from cq_offline import offline

    seen, send = [], httpx.Client.send

    def fake(self, request, **kwargs):
        body = json.loads(request.content)
        seen.append((request.url.host, body.get("model")))
        item = {"type": "message", "id": "m1", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": reply(body), "annotations": []}]}
        events = [{"type": "response.output_item.done", "output_index": 0, "item": item},
                  {"type": "response.completed", "response": {"id": "r1", "object": "response", "status": "completed",
                   "model": body.get("model"), "output": [item]}}]
        stream = "".join("event: %s\ndata: %s\n\n" % (e["type"], json.dumps(e)) for e in events)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=stream.encode(), request=request)

    httpx.Client.send = fake
    try:
        with offline():
            yield seen
    finally:
        httpx.Client.send = send
