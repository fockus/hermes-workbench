"""Summary failures on the real stock path (REQ-002, REQ-005, REQ-006; verifier fix cycle 1).

The engine comes from ``compaction.plugin.register`` + ``clone_for_agent`` + ``update_model`` and runs the
installed ``ContextCompressor.compress``. Fakes: the summary-model boundary ``call_llm`` and a private
in-process ``HERMES_HOME`` whose config routes the flash retry model.
"""
import json
from types import SimpleNamespace

import cq_contract as cq
import pytest
import cq_engine_world as world
from cq_int_world import private_home

import compaction.plugin

FLASH = "deepseek-v4.1-flash"
JUDGE_30S = ("auxiliary:\n  compression:\n    provider: openai-codex\n    model: gpt-6.2-astra\n    timeout: 120\n"
             "  goal_judge:\n    provider: opencode-go\n    model: deepseek-v4.1-flash\n    timeout: 30\n"
             "    base_url: https://judge.example/v1\n    api_mode: chat_completions\n")


def engine():
    agent, violations = world.agent_engine(SimpleNamespace(plugin=compaction.plugin))
    assert not violations
    return agent


def scripted(*steps):
    """A ``call_llm`` responder: each step is an answer text, a response or an exception; the last step repeats."""
    def responder(n, kwargs):
        step = steps[min(n, len(steps)) - 1]
        if isinstance(step, Exception):
            raise step
        return cq.llm_response(step) if isinstance(step, str) else step
    return responder


class StatusError(Exception):
    """A provider error carrying its HTTP status, as the OpenAI-compatible clients raise it."""

    def __init__(self, message, status_code):
        super().__init__(message)
        self.status_code = status_code


def response(content, finish_reason="stop"):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content),
                                                    finish_reason=finish_reason)])


def test_flash_retry_takes_the_route_but_keeps_the_compression_timeout(monkeypatch, tmp_path):
    from agent.auxiliary_client import _get_task_timeout

    private_home(monkeypatch, tmp_path, JUDGE_30S)
    with cq.fake_llm(scripted(RuntimeError("upstream 503 from summary provider"), "## Goal\nFLASH")) as calls:
        summary = engine()._generate_summary(world.history(4))

    retry = calls[1]
    assert "FLASH" in summary and retry["model"] == FLASH and retry["provider"] == "opencode-go"
    assert retry["base_url"] == "https://judge.example/v1"
    assert "timeout" not in retry and "api_mode" not in retry, "only provider, model, base_url and api_key"
    assert _get_task_timeout(retry["task"]) == 120, "the retry runs under the compression timeout"


STOCK_USER_HEADING = "## User Messages (verbatim, newest first)"


def test_a_drifted_private_helper_falls_back_to_the_stock_result_with_a_warning(monkeypatch):
    from compaction.plugin import sections

    def drifted(content, skills):  # a stock helper that grew a required parameter
        return content

    agent = engine()
    monkeypatch.setattr(sections, "_typed_user_text", drifted)
    messages = world.history()
    with cq.captured_warnings() as warnings, cq.fake_llm(world.ok()) as calls:
        out = agent.compress(messages, force=True)

    text = cq.content_of(out)
    assert len(calls) == 1, "our failure is not a summary failure: no retry"
    assert len(out) < len(messages) and "fix the parser" in text
    assert STOCK_USER_HEADING in text and "## File Index" not in text, "stock's own sections stand"
    assert any("stock result" in w.getMessage() and "TypeError" in w.getMessage() for w in warnings)


def test_a_private_helper_with_another_signature_keeps_the_stock_compressor(monkeypatch):
    import agent.context_compressor as stock_module

    monkeypatch.setattr(stock_module, "_typed_user_text", lambda content, skills: content)
    ctx = cq.FakeContext()
    with cq.captured_warnings() as warnings:
        compaction.plugin.register(ctx)

    assert ctx.engines == [] and ctx.hooks.get("transform_tool_result")
    assert any("_typed_user_text" in w.getMessage() and "stock compressor stays" in w.getMessage() for w in warnings)


ABORT_LIKE_STOCK = {
    "network": [ConnectionError("Connection refused")],
    "auth": [StatusError("Unauthorized: invalid api key", 401)],
    "quota": [RuntimeError("insufficient_quota: out of credits")],
    "auth-then-503": [StatusError("Unauthorized: invalid api key", 401), StatusError("Service Unavailable", 503)],
    "network-then-503": [ConnectionError("Connection refused"), StatusError("Service Unavailable", 503)],
}
PLACEHOLDER = {
    "empty": [response("")],
    "truncated": [response("## Goal\nfix the par", finish_reason="length")],
    "malformed": [json.JSONDecodeError("Expecting value", "<html>", 0)],
    "503": [StatusError("Service Unavailable", 503)],
}


@pytest.mark.parametrize("steps", list(ABORT_LIKE_STOCK.values()), ids=list(ABORT_LIKE_STOCK))
def test_network_and_access_failures_leave_the_session_unchanged_like_stock(monkeypatch, tmp_path, steps):
    private_home(monkeypatch, tmp_path, JUDGE_30S)
    messages = world.history()
    with cq.fake_llm(scripted(*steps)) as calls:
        out = engine().compress(messages, force=True)

    assert len(calls) == 2, "astra, then the flash retry"
    assert [m.get("content") for m in out] == [m.get("content") for m in messages], "no placeholder (#29559)"


@pytest.mark.parametrize("steps", list(PLACEHOLDER.values()), ids=list(PLACEHOLDER))
def test_other_failures_after_the_flash_retry_become_the_placeholder_with_sections(monkeypatch, tmp_path, steps):
    private_home(monkeypatch, tmp_path, JUDGE_30S)
    messages = world.history()
    with cq.fake_llm(scripted(*steps)) as calls:
        out = engine().compress(messages, force=True)

    assert len(calls) == 2 and len(out) < len(messages)
    assert "deterministic fallback" in cq.content_of(out)
    assert world.summary_sections(out, "src/f3.py", "user says 3") == []


def test_a_configured_abort_on_summary_failure_keeps_the_session_unchanged(monkeypatch, tmp_path):
    private_home(monkeypatch, tmp_path, "compression:\n  abort_on_summary_failure: true\n" + JUDGE_30S)
    messages = world.history()
    with cq.fake_llm(scripted(StatusError("Service Unavailable", 503))) as calls:
        out = engine().compress(messages, force=True)

    assert len(calls) == 2, "astra, then the flash retry"
    assert [m.get("content") for m in out] == [m.get("content") for m in messages], "the user chose abort"


@pytest.mark.parametrize("primary", [ConnectionError("Connection refused"), StatusError("Unauthorized: invalid api key", 401)],
                         ids=["network", "auth"])
def test_a_terminal_primary_failure_never_becomes_the_placeholder_after_an_overload_streak(monkeypatch, tmp_path,
                                                                                          primary):
    """Astra round 2 blocker: an overloaded flash retry that escalates stock's overload streak clears stock's
    terminal flags; the primary failure class is kept per attempt, so the history stays unchanged."""
    private_home(monkeypatch, tmp_path, JUDGE_30S)
    agent, messages = engine(), world.history()
    agent._consecutive_overload_aborts = 2  # this compressor's existing streak: the retry's 503 is the third
    with cq.fake_llm(scripted(primary, StatusError("Service Unavailable: overloaded", 503))) as calls:
        out = agent.compress(messages, force=True)

    assert len(calls) == 2, "astra, then the flash retry"
    assert [m.get("content") for m in out] == [m.get("content") for m in messages], "no placeholder (#29559)"


def test_the_flash_retry_sends_its_turns_with_decoded_key_aware_redaction(monkeypatch, tmp_path):
    """P5 (AGR-028): the Flash route is the judge's provider, so the turns its retry summarises are redacted as
    decoded JSON first: a ``token:`` line inside ``write_file`` content and an ``Authorization``-keyed output."""
    secrets = ("Hd7" + "Kq2Wm9Xc4Vb8Nz1Lp6Rt3Ys5Gf0Ja7Ue2Io9Pk", "Wc5" + "Rt8Yu1Io4Pa7Sd0Fg3Hj6Kl9Zx2Cv5Bn8Mq1Lw")
    private_home(monkeypatch, tmp_path, JUDGE_30S)
    turns = [{"role": "user", "content": "rotate the keys"},
             cq.tool_call("w", "write_file", {"path": ".env", "content": "token: %s\nmode=prod\n" % secrets[0]}),
             cq.tool_result("w", "{}"), cq.tool_call("h", "terminal", {"command": "curl -v"}),
             cq.tool_result("h", json.dumps({"headers": {"Authorization": secrets[1]}, "status": 401})),
             {"role": "assistant", "content": "rotated"}]
    with cq.fake_llm(scripted(RuntimeError("upstream 503 from summary provider"), "## Goal\nFLASH")) as calls:
        engine()._generate_summary(turns)

    retry = cq.prompt_text(calls[1])
    assert calls[1]["model"] == FLASH and [s for s in secrets if s[6:-4][:8] in retry] == []
