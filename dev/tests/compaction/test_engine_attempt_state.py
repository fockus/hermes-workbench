"""judge-C G2 and G3: one attempt context wraps the outermost summary operation, the prepared (background)
worker's included, and an attempt's failed-tool tails live on the attempt, not the shared compressor.

The prepared worker is stock's own copy (``agent.prepared_compaction._worker_copy``) calling
``_generate_summary`` directly, as ``compression.prepare_ahead: true`` runs it. Fakes: the summary-model
boundary ``call_llm`` and a private in-process ``HERMES_HOME`` whose config routes the flash retry model.
"""
import json
import threading
from types import SimpleNamespace

import cq_contract as cq
import cq_engine_world as world
from cq_int_world import private_home

import compaction.plugin
FLASH = "deepseek-v4.1-flash"


def engine():
    agent, violations = world.agent_engine(SimpleNamespace(plugin=compaction.plugin))
    assert not violations
    return agent


def test_repeated_failure_through_the_prepared_worker_makes_one_primary_and_one_flash_call(monkeypatch, tmp_path):
    from agent.prepared_compaction import _worker_copy

    private_home(monkeypatch, tmp_path)
    worker = _worker_copy(engine())

    def always_fails(n, kwargs):
        if n > 6:
            raise AssertionError("runaway retries")
        raise RuntimeError("upstream 503 from summary provider")

    with cq.fake_llm(always_fails) as calls:
        worker._generate_summary(world.history(4))

    assert [c.get("model") == FLASH for c in calls] == [False, True]


def failing_turns(tag):
    fail = json.dumps({"output": "collected 1 item\nE   %s-ERROR" % tag, "exit_code": 1})
    return [{"role": "user", "content": "run %s" % tag}, cq.tool_call(tag, "terminal", {"command": "pytest"}),
            cq.tool_result(tag, fail), {"role": "assistant", "content": "it failed"}]


def test_two_interleaved_attempts_each_carry_their_own_error_tails(monkeypatch, tmp_path):
    private_home(monkeypatch, tmp_path)
    shared = engine()
    from agent.context_compressor import ContextCompressor

    stock_prompt, a_serialized, b_done, prompts = ContextCompressor._build_summary_prompt, threading.Event(), \
        threading.Event(), {}

    def prompt(self, *args, **kwargs):  # A, serialized, builds its prompt only after B serialized and summarised
        if threading.current_thread().name == "attempt-A":
            a_serialized.set()
            b_done.wait(20)
        return stock_prompt(self, *args, **kwargs)

    monkeypatch.setattr(ContextCompressor, "_build_summary_prompt", prompt)

    def responder(n, kwargs):
        prompts[threading.current_thread().name] = cq.prompt_text(kwargs)
        return cq.llm_response("## Goal\nfix")

    def run(tag):
        if tag == "B":
            a_serialized.wait(20)
        shared._generate_summary(failing_turns(tag))
        if tag == "B":
            b_done.set()

    with cq.fake_llm(responder):
        threads = [threading.Thread(target=run, args=(t,), name="attempt-%s" % t) for t in "AB"]
        threads[0].start()
        threads[1].start()
        for t in threads:
            t.join(30)

    assert "A-ERROR" in prompts["attempt-A"] and "B-ERROR" not in prompts["attempt-A"]
    assert "B-ERROR" in prompts["attempt-B"] and "A-ERROR" not in prompts["attempt-B"]
