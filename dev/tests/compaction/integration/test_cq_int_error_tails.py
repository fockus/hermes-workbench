"""The error-tail block stays bounded (REQ-011 within REQ-001's stock bound; verifier fix cycle 1).

Real wiring as in ``test_cq_int_engine``: tool results pass the registered spill hook, so a 1 MB
output is spilled and its tail is read from the spill file. Fakes: ``call_llm`` and a private home.
"""
import json

import cq_contract as cq
from cq_int_world import Session, agent_engine, private_home

from agent.context_compressor import ContextCompressor
from compaction.plugin import register
from compaction.plugin.engine import ERROR_TAILS

BLOCK_CHARS = 24_000


def huge_failures_session(ctx):
    s = Session(ctx)
    s.user("GOAL: make the build pass")
    for i in range(30):
        output = "BUILD-%02d-START " % i + "x" * 1_000_000 + " BUILD-%02d-END" % i
        s.tool("terminal", {"command": "npm run build %d" % i}, json.dumps({"output": output, "exit_code": 2}))
        s.assistant("build %d failed" % i)
        s.user("try again %d" % i)
    for i in range(40):
        s.tool("terminal", {"command": "ls %d" % i}, json.dumps({"output": "ok\n" * 300, "exit_code": 0}))
        s.assistant("ok %d" % i)
    return s.messages


def summary_prompt(compressor, messages):
    with cq.fake_llm(lambda n, kw: cq.llm_response("## Goal\nmake the build pass")) as calls:
        compressor.compress(messages, force=True)
    return cq.prompt_text(calls[0])


def test_thirty_huge_failed_outputs_keep_the_summary_prompt_near_stocks_bound(monkeypatch, tmp_path):
    private_home(monkeypatch, tmp_path)
    ctx = cq.FakeContext()
    register(ctx)

    prompt = summary_prompt(agent_engine(ctx), huge_failures_session(ctx))

    block = prompt[prompt.index(ERROR_TAILS) + len(ERROR_TAILS):]
    assert len(block) <= BLOCK_CHARS, "the error-tail block is capped"
    stock_bound = ContextCompressor._SUMMARY_INPUT_MAX_CHARS + 10_000  # sampled records plus the system prompt
    assert len(prompt) <= stock_bound + BLOCK_CHARS, "stock's bounded input plus the bounded block"
    assert "BUILD-29-END" in block and "BUILD-28-END" in block, "the newest failed outputs are kept"
    assert "BUILD-00-END" not in block and "older failed output(s) left out" in block, "older ones are cut, with a note"
    assert "chars cut]" in block, "a 1 MB line is cut to its head and end"
