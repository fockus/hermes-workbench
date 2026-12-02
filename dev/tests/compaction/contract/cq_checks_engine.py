"""Checkers for the engine (REQ-001…006, REQ-022, REQ-023).

Product surface: ``compaction.plugin.register(ctx)``; ``compaction.plugin.engine.QualityCompressor``
(a subclass of the stock ``agent.context_compressor.ContextCompressor``); and
``compaction.plugin.engine.check_config(config) -> list[str]`` (problems in a Hermes config dict).
The summary model boundary is ``call_llm``; every other part is the installed stock code.
"""
import copy
import inspect
import threading
import time

import cq_contract as cq
import cq_engine_world as w

PUBLIC_SEAMS = {"name", "compress", "clone_for_agent", "update_model", "tail_token_budget",
                "on_session_reset", "on_session_start", "on_session_end"}
APPLIED = {
    "compression": {"threshold": 0.75, "threshold_tokens": 200000, "codex_gpt55_autoraise": False,
                    "hygiene_hard_message_limit": 5000, "prepare_ahead": True},
    "auxiliary": {"compression": {"provider": "openai-codex", "model": "gpt-6.2-astra"}},
}


def _stock():
    from agent.context_compressor import ContextCompressor
    from agent.context_engine import ContextEngine

    return ContextCompressor, ContextEngine


def _overrides(cls, base) -> set:
    names = set()
    for klass in cls.__mro__:
        if klass is base or not issubclass(klass, base):
            break
        names |= {n for n in vars(klass) if hasattr(base, n) and not n.startswith("__")}
    return names


def check_req_001(p, tmp) -> list:
    stock_cls, engine_base = _stock()
    engine, v = w.registered(p)
    if engine is None:
        return v
    if type(engine) is not p.engine.QualityCompressor:
        v.append("the registered engine is %s, not QualityCompressor" % type(engine).__name__)
    if not isinstance(engine, stock_cls) or type(engine) is stock_cls:
        v.append("the registered engine does not extend the stock ContextCompressor")
    if not isinstance(engine, engine_base):
        v.append("the registered engine is not a ContextEngine")
    if not engine.name or engine.name == "compressor":
        v.append("engine name %r cannot be selected by context.engine" % engine.name)
    extra = {n for n in _overrides(type(engine), stock_cls) if not n.startswith("_")} - PUBLIC_SEAMS
    if extra:
        v.append("public stock behaviour replaced outside the spec's seams: %s" % sorted(extra))
    return v


def _changed(self, *args, cq_changed_signature=None, **kwargs):
    return None


def check_req_002(p, tmp) -> list:
    stock_cls, _ = _stock()
    methods = sorted(n for n in _overrides(p.engine.QualityCompressor, stock_cls)
                     if n != "name" and callable(getattr(stock_cls, n, None)))
    if not methods:
        return ["QualityCompressor overrides no stock method, so no interface is checked"]
    engine, v = w.registered(p)
    if engine is None:
        v.append("the unchanged stock interface did not register the engine")
    for name in methods:
        had, original = name in vars(stock_cls), vars(stock_cls).get(name)
        is_cls = isinstance(inspect.getattr_static(stock_cls, name), classmethod)
        setattr(stock_cls, name, classmethod(_changed) if is_cls else _changed)
        try:
            with cq.captured_warnings() as warnings:
                ctx = cq.FakeContext()
                p.plugin.register(ctx)
        finally:
            if had:
                setattr(stock_cls, name, original)
            else:
                delattr(stock_cls, name)
        if ctx.engines:
            v.append("engine registered although stock %s changed its signature" % name)
        if not warnings:
            v.append("no warning logged when stock %s changed its signature" % name)
    return v


def _mutated(path: tuple, value) -> dict:
    conf = copy.deepcopy(APPLIED)
    node = conf
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return conf


def _config_violations(p, mutations) -> list:
    v = []
    problems = p.engine.check_config(copy.deepcopy(APPLIED))
    if problems:
        v.append("check_config rejects the applied config: %s" % problems)
    for path, value in mutations:
        if not p.engine.check_config(_mutated(path, value)):
            v.append("check_config accepts %s=%r" % (".".join(path), value))
    return v


def check_req_003(p, tmp) -> list:
    v = _config_violations(p, [(("compression", "threshold"), 0.5),
                               (("compression", "threshold_tokens"), 400000),
                               (("compression", "hygiene_hard_message_limit"), 400),
                               (("compression", "codex_gpt55_autoraise"), True)])
    for window in (1_000_000, 272_000, 128_000):
        engine, ev = w.agent_engine(p, window)
        if engine is None:
            return v + ev
        want = w.stock(window).threshold_tokens
        if engine.threshold_tokens != want:
            v.append("window %d: threshold_tokens %s, expected %s (75%% capped at 200000)"
                     % (window, engine.threshold_tokens, want))
    return v


def check_req_004(p, tmp) -> list:
    stock_cls, _ = _stock()
    v = _config_violations(p, [(("auxiliary", "compression", "model"), "gpt-5"),
                               (("auxiliary", "compression", "provider"), "openrouter"),
                               (("compression", "prepare_ahead"), False)])
    engine, ev = w.agent_engine(p)
    if engine is None:
        return v + ev
    if not isinstance(engine, stock_cls):
        v.append("Hermes attaches prepare-ahead only to ContextCompressor instances")
    with cq.fake_llm(w.ok(), p.engine) as calls:
        engine._generate_summary(w.history(4))
    if not calls:
        return v + ["no summary call was made"]
    if calls[0].get("task") != "compression" or calls[0].get("model") not in (None, "", "gpt-6.2-astra"):
        v.append("first summary call is not on the auxiliary.compression route: task=%r model=%r"
                 % (calls[0].get("task"), calls[0].get("model")))
    return v


def check_req_005(p, tmp) -> list:
    engine, v = w.agent_engine(p)
    if engine is None:
        return v
    def responder(n, kwargs):
        return w.failing(n, kwargs) if n == 1 else cq.llm_response("## Goal\nFLASH-SUMMARY")

    with cq.fake_llm(responder, p.engine) as calls:
        result = engine._generate_summary(w.history(4)) or ""
    if len(calls) != 2:
        v.append("%d summary calls after one failure, expected exactly one retry" % len(calls))
    if len(calls) > 1 and not str(calls[1].get("model") or "").endswith(w.FLASH):
        v.append("the retry used model %r, not %s" % (calls[1].get("model"), w.FLASH))
    if "FLASH-SUMMARY" not in result:
        v.append("the retry's summary was not used")
    return v


def check_req_006(p, tmp) -> list:
    engine, v = w.agent_engine(p)
    if engine is None:
        return v
    messages = w.history()
    with cq.fake_llm(w.failing, p.engine):
        out = engine.compress(messages, force=True)
    if len(out) >= len(messages):
        v.append("with both summary calls failing the middle was not replaced")
    return v + w.summary_sections(out, "src/f3.py", "user says 3")


def check_req_022(p, tmp) -> list:
    base, v = w.registered(p)
    if base is None:
        return v
    try:
        a, b = base.clone_for_agent(), base.clone_for_agent()
    except Exception as exc:
        return ["clone_for_agent failed for a subagent: %s" % exc]
    if type(a) is not p.engine.QualityCompressor or a is base or a is b:
        v.append("clone_for_agent did not return a fresh QualityCompressor")
    a.update_model(model=w.MODEL, context_length=1_000_000)
    b.update_model(model=w.MODEL, context_length=128_000)
    if a.threshold_tokens == b.threshold_tokens:
        v.append("subagent clones share budget state")
    prompt = "\n".join(m["content"] for m in b._build_summary_prompt("CONTENT", 2000, None, "", True))
    if "## Current Work" not in prompt or "## Next Step" not in prompt:
        v.append("a subagent clone does not use the engine's summary template")
    return v


def check_req_023(p, tmp) -> list:
    engine, v = w.agent_engine(p)
    if engine is None:
        return v
    release, entered = threading.Event(), threading.Event()

    def slow(n, kwargs):
        entered.set()
        release.wait(20)
        return cq.llm_response("## Goal\nfirst")

    first_input, second_input, second, t = w.history(), w.history(), [], None
    with cq.fake_llm(slow, p.engine) as calls:
        first = threading.Thread(target=engine.compress, args=(first_input,), kwargs={"force": True})
        first.start()
        try:
            if not entered.wait(10):
                return v + ["the first compaction never reached the summarizer"]
            started = time.monotonic()
            t = threading.Thread(target=lambda: second.append(engine.compress(second_input, force=True)))
            t.start()
            t.join(5)
            if t.is_alive():
                v.append("the second compaction waited %.0fs instead of skipping" % (time.monotonic() - started))
            elif len(calls) != 1:
                v.append("the second compaction called the summarizer")
            elif second[0] != w.history():
                v.append("the skipped compaction changed the messages")
        finally:
            release.set()
            first.join(20)
            if t is not None:
                t.join(20)
    return v
