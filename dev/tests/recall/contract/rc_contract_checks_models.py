"""Checks REQ-016, 017, 019, 026: embedder identity and interface (fake ONNX session), the evaluation
harness, idle unload, and the background dense rebuild on a model change."""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path

import rc_contract_fixtures as fx
from rc_contract_harness import eventually, require
from rc_contract_service import FakeEmbedder, query, running

CORPUS = {"otter.md": "the otter dam inspection report", "heron.md": "the heron nesting count",
          "lynx.md": "the lynx trail camera log"}
SURVEYS = {"vole.md": "survey of meadow voles", "eel.md": "survey of river eels", "moss.md": "survey of moss beds",
           "cone.md": "survey of pine cones", "wren.md": "survey of rock wrens"}
RATE = re.compile(r"(?<![\d.])(0?\.750*|75(\.0+)?\s*%)(?!\d)")


def _model_meta(env) -> list:
    return [v for (v,) in query(env, "SELECT value FROM index_meta WHERE key = 'model_id'")]


def check_req_016(product, env, monkeypatch):
    r = "REQ-016"
    fx.fake_models(env, monkeypatch, "alpha beta retries".split())
    ids = set()
    for name in fx.MODELS:
        before = len(fx.FakeOnnxSession.opened)
        emb = product.load_embedder(name)
        model_id, dims = getattr(emb, "model_id", None), getattr(emb, "dimensions", None)
        require(r, isinstance(model_id, str) and model_id and isinstance(dims, int) and dims > 0
                and isinstance(getattr(emb, "max_tokens", None), int), "`%s` lacks the Embedder identity" % name)
        docs, vec = emb.embed_documents(["alpha beta", "retries"]), emb.embed_query("alpha")
        require(r, len(docs) == 2 and all(len(v) == dims for v in docs) and len(vec) == dims,
                "`%s` does not embed through the Embedder interface" % name)
        require(r, any(Path(p).parent.name == name for p in fx.FakeOnnxSession.opened[before:]),
                "`%s` did not open its own model file" % name)
        require(r, callable(getattr(emb, "unload", None)), "`%s` has no unload()" % name)
        emb.unload()
        ids.add(model_id)
    require(r, len(ids) == 3, "the three models do not have distinct model ids: %r" % ids)
    require(r, fx.FakeOnnxSession.opened, "no embedder ran on its ONNX model")
    fx.write(fx.general_bank(env) / "otter.md", CORPUS["otter.md"])
    with running(product, env, embedder=FakeEmbedder("fake/model-16")) as svc:
        svc.find("otter dam", "otter")
        meta = _model_meta(env)
    require(r, meta == ["fake/model-16"], "the index does not record the embedding model: %r" % meta)


def check_req_017(product, env, monkeypatch):
    r = "REQ-017"
    for name, text in {**CORPUS, **SURVEYS}.items():
        fx.write(fx.general_bank(env) / name, "# %s\n\n%s\n" % (name, text))
    # Three questions find their source; the fourth ("survey") ranks its source below the five survey
    # documents, a known miss: the top-5 hit rate is 0.75.
    asked = [{"question": text.replace("the ", ""), "source": name} for name, text in CORPUS.items()]
    asked.append({"question": "survey", "source": "otter.md"})
    questions = fx.write(env.root / "questions.jsonl", "".join(json.dumps(q) + "\n" for q in asked))
    fx.fake_models(env, monkeypatch, " ".join([*CORPUS.values(), *SURVEYS.values()]).split())
    out = product.run_eval(["--questions", str(questions), "--models", ",".join(fx.MODELS)])
    low = out.lower()
    require(r, all(m in out for m in fx.MODELS), "the evaluation report does not cover every model: %r" % out[:400])
    require(r, re.search(r"top.?5", low) and "p95" in low and "peak" in low,
            "the report lacks top-5 hit rate, p95 latency or peak memory: %r" % out[:400])
    rows = [line for line in out.splitlines() if any(m in line for m in fx.MODELS) and re.search(r"\d", line)]
    require(r, len(rows) >= 3, "no per-model measurements in the report: %r" % out[:400])
    for model in fx.MODELS:
        require(r, any(RATE.search(line) for line in rows if model in line),
                "the top-5 hit rate of `%s` is not the measured 0.75: %r" % (model, out[:400]))


def check_req_019(product, env, monkeypatch):
    r = "REQ-019"
    fx.write(fx.general_bank(env) / "ibex.md", "# Ibex\n\nthe ibex grazing note\n")
    embedder = FakeEmbedder()
    with running(product, env, embedder=embedder) as svc:
        svc.find("ibex grazing", "ibex")
        require(r, svc.status().get("loaded") is True, "status does not report the model loaded after use")
        env.clock.advance(29 * 60)
        early = svc.status().get("loaded"), embedder.unloads
        env.clock.advance(65)
        unloaded = eventually(lambda: embedder.unloads >= 1, 8)  # no request: the background idle check
        after = svc.status().get("loaded")
        svc.hits("ibex grazing")
        reloaded = svc.status().get("loaded")
    require(r, early == (True, 0), "the model was unloaded before 30 idle minutes: %r" % (early,))
    require(r, unloaded, "the model stayed loaded after 30 idle minutes with no request")
    require(r, after is False, "status still reports the model loaded after the idle unload")
    require(r, reloaded is True, "a search after the idle unload did not load the model again")


def check_req_026(product, env, monkeypatch):
    r = "REQ-026"
    for name, text in CORPUS.items():
        fx.write(fx.general_bank(env) / name, "# %s\n\n%s\n" % (name, text))
    with running(product, env, embedder=FakeEmbedder("fake/model-a")) as svc:
        require(r, svc.find("otter dam inspection", "otter"), "the first model did not index the bank")
    gate = threading.Event()
    try:
        emb_b = FakeEmbedder("fake/model-b", dimensions=48, gate=gate)
        with running(product, env, embedder=emb_b) as svc:
            during = svc.search("otter dam inspection")
            status = svc.status()
            gate.set()
            done = eventually(lambda: _model_meta(env) == ["fake/model-b"]
                              and svc.search("otter dam inspection").get("degraded") is False, 10)
    finally:
        gate.set()
    require(r, during["hits"] and during.get("degraded") is True,
            "keyword search did not keep serving (degraded) during the rebuild: %r" % during)
    state = (status.get("rebuild") or {}).get("state")
    require(r, status.get("model") == "fake/model-b" and state not in (None, "", "idle", "done"),
            "status does not report the new model and a running rebuild: %r" % status.get("rebuild"))
    require(r, done, "the dense vectors were not rebuilt for the new model")
    require(r, all(any(text in d for d in emb_b.documents) for text in CORPUS.values()),
            "the new model did not re-embed every chunk")
    stored = query(env, "SELECT DISTINCT model_id, dim FROM vectors")
    require(r, stored == [("fake/model-b", 48)], "stored vectors were not replaced by the new model: %r" % stored)
