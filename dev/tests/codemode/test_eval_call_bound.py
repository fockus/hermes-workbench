"""The printed call bound covers provider retries (track CE2 stage 3): a hard per-attempt cap on the eval
agent's physical model sends refuses the send past it and ends the attempt as rejected. A real stock AIAgent
and stock retry loop; only the model transport is faked (5xx errors, read_file tool calls)."""

import functools
import json
import re
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest

ROUTE = {"model": "m", "provider": "openrouter", "base_url": "https://openrouter.ai/api/v1", "api_key": "stub-key",
         "api_mode": "chat_completions"}


class Transport:
    """Every physical send of every client: a 5xx on each send, or on every other one (``flaky``), the
    others answering with one read_file call, so the model never stops on its own."""

    def __init__(self, flaky=False):
        self.sends, self.flaky = 0, flaky

    def send(self, **kwargs):
        self.sends += 1
        if not self.flaky or self.sends % 2:
            request = httpx.Request("POST", ROUTE["base_url"] + "/chat/completions")
            raise openai.InternalServerError("upstream 503", response=httpx.Response(503, request=request), body=None)
        call = SimpleNamespace(id="c%d" % self.sends, type="function",
                               function=SimpleNamespace(name="read_file", arguments=json.dumps({"path": "config.ini"})))
        message = SimpleNamespace(content="", tool_calls=[call])
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")], model="m",
                               usage=None)

    def client(self, *args, **kwargs):
        client = MagicMock()
        client.chat.completions.create.side_effect = self.send
        return client


@pytest.fixture
def transport(hermes, isolated_home):
    (isolated_home / "logs").mkdir(exist_ok=True)
    wire = Transport()
    with patch("agent.process_bootstrap.OpenAI", side_effect=lambda *a, **k: wire.client()), \
            patch("agent.model_metadata.fetch_model_metadata", return_value={}), \
            patch("agent.retry_utils.jittered_backoff", return_value=0.0):  # stock's waits, not its retries
        yield wire


def test_eval_sends_never_exceed_the_printed_bound(transport, monkeypatch, tmp_path, capsys):
    from codemode.eval import cli as eval_cli
    from codemode.eval import route_choice
    from test_eval_preflight import eval_args

    monkeypatch.setattr(route_choice, "resolve", lambda name, configured: dict(ROUTE))

    code = eval_cli.run(eval_args("--model", "luna", "--repeats", "1", "--tasks", "s-read-port"), root=tmp_path,
                       preflight=lambda factory, root: None)

    out = capsys.readouterr().out
    line = next(x for x in out.splitlines() if x.startswith("codemode eval bounds"))
    bound = int(re.search(r"at most (\d+) model requests", line).group(1))
    assert code == 1 and 0 < transport.sends <= bound
    assert "before provider retries" not in line and "retries included" in line


def test_eval_refuses_the_send_past_the_bound(transport, tmp_path):
    from codemode.eval import live

    transport.flaky = True  # each model call fails once, then asks for another tool call: ~2 sends per iteration
    runner = live.make_runner(functools.partial(live.hermes_agent, route=ROUTE), tmp_path)

    out = runner({"id": "s-read-port", "class": "short"}, "direct")

    per_attempt = live.MAX_ITERATIONS + 2
    assert transport.sends == per_attempt
    assert out["accepted"] is False and "bound of %d model requests" % per_attempt in out["error"]


def test_eval_bound_covers_the_directsdk_re_send_after_a_401():
    from codemode.eval import cli as eval_cli
    from codemode.eval import live, route_choice, send_bound

    wire = []  # every request that reached the upstream

    def create(**kwargs):  # the DirectSDK plugin: a 401 refreshes the login, then the same call sends again
        wire.append("401")
        wire.append("200")
        return "answer"

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    agent = send_bound.cap(SimpleNamespace(_create_request_openai_client=lambda *a, **k: client),
                           live.MAX_SENDS, send_bound.sends_per_call({"base_url": route_choice.ENDPOINTS["haiku"]}))
    printed = live.MAX_SENDS * send_bound.sends_per_call({"base_url": route_choice.ENDPOINTS["haiku"]})

    with pytest.raises(send_bound.SendRefused, match="bound of %d model requests" % printed):
        for _ in range(printed + 1):
            agent._create_request_openai_client().chat.completions.create(model="haiku")

    assert len(wire) <= printed and wire[-1] == "200"  # no re-send past the bound reached the upstream
    assert eval_cli.send_bound is send_bound  # the printed bound reads the same per-call charge
