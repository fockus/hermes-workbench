"""Quality engine (compaction-quality Task 2: REQ-001…006, REQ-022, REQ-023, scenario 1).

Runs against the installed Hermes ``ContextCompressor``; the only fake is the summary-model
boundary ``call_llm``. The engine is taken from ``compaction.plugin.register`` the way Hermes
gets it, then ``clone_for_agent()`` + ``update_model()`` as ``agent_init`` does per agent.
"""
import copy
import json
import logging
import threading
from types import SimpleNamespace

import pytest

import agent.context_compressor as stock_module
from agent.context_compressor import ContextCompressor

FLASH = "deepseek-v4.1-flash"
APPLIED = {
    "compression": {"threshold": 0.75, "threshold_tokens": 200000, "codex_gpt55_autoraise": False,
                    "hygiene_hard_message_limit": 5000, "prepare_ahead": True},
    "auxiliary": {"compression": {"provider": "openai-codex", "model": "gpt-6.2-astra"}},
}


class Ctx:
    def __init__(self):
        self.hooks, self.engines = {}, []

    def register_hook(self, name, callback, **_):
        self.hooks.setdefault(name, []).append(callback)

    def register_context_engine(self, engine):
        self.engines.append(engine)


def registered():
    from compaction.plugin import register

    ctx = Ctx()
    register(ctx)
    return ctx


def agent_engine(window=272_000):
    (engine,) = registered().engines
    clone = engine.clone_for_agent()
    clone.update_model(model="main-model", context_length=window)
    return clone


def history(turns=40):
    out = [{"role": "system", "content": "sys"}, {"role": "user", "content": "GOAL: fix the parser"}]
    for i in range(turns):
        cid = "c%d" % i
        out.append({"role": "assistant", "content": "", "tool_calls": [{
            "id": cid, "type": "function",
            "function": {"name": "read_file", "arguments": json.dumps({"path": "src/f%d.py" % i})}}]})
        out.append({"role": "tool", "tool_call_id": cid, "content": ("line %d " % i) * 1000})
        out.append({"role": "user", "content": "user says %d" % i})
        out.append({"role": "assistant", "content": "ok %d" % i})
    return out


def reply(text):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason="stop")])


ROUTED = "fallback_providers:\n  - provider: opencode-go\n    model: glm-5.3\n" \
         "auxiliary:\n  goal_judge:\n    provider: opencode-go\n    model: deepseek-v4.1-flash\n"


def hermes_config(monkeypatch, tmp_path, text):
    """A private Hermes home whose config.yaml is ``text`` (in-process only; the real home is never read)."""
    home = tmp_path / "hermes"
    home.mkdir(exist_ok=True)
    (home / "config.yaml").write_text(text)
    monkeypatch.setenv("HERMES_HOME", str(home))


@pytest.fixture
def llm(monkeypatch, tmp_path):
    """The summary model boundary, under a Hermes config that routes the flash model: ``llm.script`` steps are a str (answer), an Exception (failure)
    or a callable returning the answer; the last step repeats.

    Like the real ``call_llm`` it reports the route it selected through ``route_info``.
    """
    state = SimpleNamespace(calls=[], script=[])

    def call_llm(**kwargs):
        state.calls.append(kwargs)
        if kwargs.get("route_info") is not None:
            kwargs["route_info"].update(provider=kwargs.get("provider") or "openai-codex",
                                        model=kwargs.get("model") or "gpt-6.2-astra")
        step = state.script[min(len(state.calls), len(state.script)) - 1]
        if isinstance(step, Exception):
            raise step
        return reply(step() if callable(step) else step)

    monkeypatch.setattr(stock_module, "call_llm", call_llm)
    hermes_config(monkeypatch, tmp_path, ROUTED)
    return state


def test_register_installs_quality_engine_over_stock_and_keeps_spill_hook():
    ctx = registered()

    assert len(ctx.engines) == 1
    engine = ctx.engines[0]
    assert isinstance(engine, ContextCompressor) and type(engine) is not ContextCompressor
    assert engine.name not in ("", "compressor")
    assert ctx.hooks.get("transform_tool_result")


def test_signature_check_passes_against_installed_stock():
    from compaction.plugin import engine

    assert engine.signature_mismatches() == []


def test_stock_without_an_overridden_method_falls_back_with_warning(monkeypatch, caplog):
    monkeypatch.delattr(ContextCompressor, "_abort_on_summary_failure")

    with caplog.at_level(logging.WARNING):
        ctx = registered()

    assert ctx.engines == []
    assert ctx.hooks.get("transform_tool_result"), "spill must keep working on the stock compressor"
    assert any("_abort_on_summary_failure" in r.getMessage() for r in caplog.records)


def test_stock_with_a_changed_signature_falls_back_with_warning(monkeypatch, caplog):
    def compress(self, messages, *, budget=None):
        return messages

    monkeypatch.setattr(ContextCompressor, "compress", compress)
    with caplog.at_level(logging.WARNING):
        ctx = registered()

    assert ctx.engines == []
    assert any("compress" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("window, trigger", [(128_000, 96_000), (272_000, 200_000), (1_000_000, 200_000)])
def test_trigger_is_75_percent_capped_at_200k_tokens(window, trigger):
    assert agent_engine(window).threshold_tokens == trigger


def test_check_config_accepts_the_applied_config():
    from compaction.plugin.engine import check_config

    assert check_config(copy.deepcopy(APPLIED)) == []


@pytest.mark.parametrize("path, value", [
    (("compression", "threshold"), 0.5), (("compression", "threshold_tokens"), 400000),
    (("compression", "codex_gpt55_autoraise"), True), (("compression", "hygiene_hard_message_limit"), 400),
    (("compression", "prepare_ahead"), False), (("auxiliary", "compression", "model"), "gpt-5"),
    (("auxiliary", "compression", "provider"), "openrouter"), (("compression", "prepare_ahead"), 1),
])
def test_check_config_names_each_deviation(path, value):
    from compaction.plugin.engine import check_config

    conf = copy.deepcopy(APPLIED)
    node = conf
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value

    problems = check_config(conf)

    assert len(problems) == 1 and ".".join(path) in problems[0]


def test_check_config_reports_missing_keys():
    from compaction.plugin.engine import check_config

    assert len(check_config({})) == 7


def test_summary_goes_to_the_compression_route(llm):
    llm.script = ["## Goal\nfix the parser"]

    summary = agent_engine()._generate_summary(history(4))

    assert len(llm.calls) == 1
    assert llm.calls[0]["task"] == "compression" and not llm.calls[0].get("model")
    assert "fix the parser" in summary


def test_failed_summary_retries_once_on_flash_through_the_configured_provider(llm):
    llm.script = [RuntimeError("upstream 503 from summary provider"), "## Goal\nFLASH-SUMMARY"]

    summary = agent_engine()._generate_summary(history(4))

    assert len(llm.calls) == 2
    assert llm.calls[1]["model"] == FLASH and llm.calls[1]["provider"] == "opencode-go"
    assert "FLASH-SUMMARY" in summary


@pytest.mark.parametrize("config", ["model:\n  default: gpt-6.2-astra\n  provider: openai-codex\n", ""],
                         ids=["flash-not-routed", "no-config"])
def test_unroutable_flash_skips_the_retry_with_a_warning_and_places_the_placeholder(
        llm, monkeypatch, tmp_path, caplog, config):
    hermes_config(monkeypatch, tmp_path, config)
    llm.script = [RuntimeError("upstream 503 from summary provider")]
    messages = history()

    with caplog.at_level(logging.WARNING):
        out = agent_engine().compress(messages, force=True)

    assert len(llm.calls) == 1, "no retry without a route for the flash model"
    assert any(FLASH in r.getMessage() and "not routed" in r.getMessage() for r in caplog.records)
    assert len(out) < len(messages) and "deterministic fallback" in "\n".join(str(m.get("content")) for m in out)


def test_both_summaries_failing_make_the_middle_a_placeholder(llm):
    llm.script = [RuntimeError("upstream 503 from summary provider")] * 3
    messages = history()

    out = agent_engine().compress(messages, force=True)

    assert len(llm.calls) == 2, "astra then flash; no third attempt on the main model"
    assert len(out) < len(messages)
    text = "\n".join(str(m.get("content")) for m in out)
    assert "deterministic fallback" in text
    assert "GOAL: fix the parser" in text


def test_retry_route_does_not_stick_to_later_summaries(llm):
    engine = agent_engine()
    llm.script = [RuntimeError("upstream 503"), RuntimeError("upstream 503"), "## Goal\nlater"]
    engine.compress(history(), force=True)

    engine._generate_summary(history(4), bypass_cooldown=True)  # past the stock failure cooldown

    assert len(llm.calls) == 3
    assert not llm.calls[2].get("model") and llm.calls[2]["task"] == "compression"


def test_concurrent_second_compaction_of_a_session_is_skipped(llm):
    engine = agent_engine()
    entered, release = threading.Event(), threading.Event()

    def slow():
        entered.set()
        release.wait(20)
        return "## Goal\nfirst"

    llm.script = [slow, "## Goal\nsecond"]
    first = threading.Thread(target=engine.compress, args=(history(),), kwargs={"force": True})
    first.start()
    try:
        assert entered.wait(10)
        second_input = history()
        second = engine.compress(second_input, force=True)
    finally:
        release.set()
        first.join(20)

    assert second is second_input and second == history()
    assert len(llm.calls) == 1


def test_compaction_runs_again_after_the_first_finishes(llm):
    engine = agent_engine()
    llm.script = ["## Goal\nfirst", "## Goal\nsecond"]
    messages = history()

    engine.compress(messages, force=True)
    out = engine.compress(history(), force=True)

    assert len(llm.calls) == 2 and len(out) < len(messages)


def test_subagent_clones_are_independent_quality_engines():
    (base,) = registered().engines

    a, b = base.clone_for_agent(), base.clone_for_agent()
    a.update_model(model="kimi-k3", context_length=1_000_000)
    b.update_model(model="gpt-6.2-astra", context_length=128_000)

    assert type(a) is type(base) and a is not b and a is not base
    assert (a.threshold_tokens, b.threshold_tokens) == (200_000, 96_000)
