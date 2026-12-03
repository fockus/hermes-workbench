"""Honest eval report (AGR-095, I-062): fresh and cached input, cost, requests per attempt and tool
errors are reported per class and mode; the gate's token criterion counts fresh input (uncached input
plus cache writes) and the report header says so; the old gross sum stays as an extra column."""

import contextlib

from codemode.eval import cli, live, rollout_gate, run_eval, send_bound, tally

TASKS = [{"id": "t-short", "class": "short"}]


def runner_with(direct, on):
    def runner(task, mode):
        fresh, cached = direct if mode == "direct" else on
        return {"accepted": True, "fresh_tokens": fresh, "cached_tokens": cached, "cost": 0.01 if mode == "direct"
                else 0.02, "seconds": 1.0, "calls": 3, "requests": 4, "tool_errors": {"write_file": 2, "patch": 1}}
    return runner


def test_the_report_has_fresh_cached_gross_cost_requests_and_tool_error_columns():
    report = run_eval(TASKS, runner_with((1000, 500), (400, 9000)), repeats=2)
    cell = report["classes"]["short"]["on"]
    verdict = rollout_gate(report)

    text = cli.format_report(report, verdict)

    assert cell["gross_input_tokens"] == 2 * (400 + 9000) and cell["requests_per_attempt"] == 4
    assert cell["tool_errors"] == 6 and cell["tool_errors_by_tool"] == {"write_file": 4, "patch": 2}
    header = text.splitlines()[1]
    for column in ("fresh_input_tokens", "cached_input_tokens", "gross_input_tokens", "cost", "requests_per_attempt",
                   "tool_errors"):
        assert column in header
    assert "fresh" in text.lower() and "cache-write" in text and "gross" in text


def test_the_token_criterion_counts_fresh_input_so_a_big_cache_read_does_not_hide_a_saving():
    report = run_eval(TASKS, runner_with((1000, 0), (300, 50_000)), repeats=1)

    verdict = rollout_gate(report)

    assert not any("input tokens dropped" in r for r in verdict.reasons)


def test_the_token_criterion_still_fails_when_fresh_input_does_not_drop_enough():
    report = run_eval(TASKS, runner_with((1000, 0), (900, 0)), repeats=1)

    assert any("input tokens dropped" in r and "fresh" in r for r in rollout_gate(report).reasons)


def test_a_run_record_carries_requests_and_a_per_tool_error_tally(tmp_path):
    class Agent:
        session_api_calls = 7
        session_input_tokens = session_cache_write_tokens = session_cache_read_tokens = 1
        session_cost_status, session_estimated_cost_usd = "estimated", 0.0

        def __init__(self, mode, session_id, cwd):
            self.session_id = session_id

        def run_conversation(self, prompt):
            calls = [{"id": "a", "function": {"name": "write_file"}}, {"id": "b", "function": {"name": "read_file"}},
                     {"id": "c", "function": {"name": "write_file"}}]
            tools = [{"role": "tool", "tool_call_id": "a", "content": '{"error": "Orchestrator mode (balanced): no"}'},
                     {"role": "tool", "tool_call_id": "b", "content": '{"content": "x"}'},
                     {"role": "tool", "tool_call_id": "c", "content": '{"error": "Orchestrator mode (balanced): no"}'}]
            return {"final_response": "8431", "messages": [{"role": "assistant", "tool_calls": calls}, *tools]}

    record = live.make_runner(Agent, tmp_path)({"id": "s-read-port", "class": "short"}, "on")

    assert record["requests"] == 7 and record["tool_errors"] == {"write_file": 2}


LOOP = "\n\n[Tool loop warning: repeated_failure; count=3; stop retrying]"


class Quiet:
    session_api_calls = 1
    session_input_tokens = session_cache_write_tokens = session_cache_read_tokens = 1
    session_cost_status, session_estimated_cost_usd = "estimated", 0.0

    def __init__(self, mode, session_id, cwd):
        self.session_id = session_id

    def run_conversation(self, prompt):
        return {"final_response": "8431", "messages": []}


def test_a_direct_error_with_an_appended_tool_loop_warning_is_counted(tmp_path):
    class Agent(Quiet):
        def run_conversation(self, prompt):
            calls = [{"id": "a", "function": {"name": "write_file"}}]
            tools = [{"role": "tool", "tool_call_id": "a", "content": '{"error": "no space"}' + LOOP}]
            return {"final_response": "8431", "messages": [{"role": "assistant", "tool_calls": calls}, *tools]}

    record = live.make_runner(Agent, tmp_path)({"id": "s-read-port", "class": "short"}, "direct")

    assert record["tool_errors"] == {"write_file": 1}


def test_a_nested_error_a_script_caught_is_counted_once_from_the_completion_event(hermes, tmp_path):
    from hermes_cli.plugins import get_plugin_manager

    class Agent(Quiet):
        def run_conversation(self, prompt):
            events = [("n1", "write_file", "error"), ("n1", "write_file", "error"), ("n2", "read_file", "ok"),
                      ("o1", "codemode", "ok")]
            for call_id, name, status in events:
                for callback in list(get_plugin_manager()._hooks["post_tool_call"]):
                    callback(tool_name=name, tool_call_id=call_id, session_id=self.session_id, status=status,
                             result="{}")
            for callback in list(get_plugin_manager()._hooks["post_tool_call"]):  # another session in the process
                callback(tool_name="patch", tool_call_id="z", session_id="chat-1", status="error", result="{}")
            calls = [{"id": "o1", "function": {"name": "codemode"}}]
            tools = [{"role": "tool", "tool_call_id": "o1", "content": '{"result_json": "1", "error": null}'}]
            return {"final_response": "8431", "messages": [{"role": "assistant", "tool_calls": calls}, *tools]}

    before = list(get_plugin_manager()._hooks.get("post_tool_call", []))

    record = live.make_runner(Agent, tmp_path)({"id": "s-read-port", "class": "short"}, "on")

    assert record["tool_errors"] == {"write_file": 1}
    assert get_plugin_manager()._hooks.get("post_tool_call", []) == before


def test_an_event_and_a_tool_message_for_the_same_call_count_once():
    messages = [{"role": "assistant", "tool_calls": [{"id": "a", "function": {"name": "write_file"}}]},
                {"role": "tool", "tool_call_id": "a", "content": '{"error": "no"}'}]

    assert tally.tool_errors(messages, {"a": "write_file"}) == {"write_file": 1}


class Client:
    """A model client whose first send times out and whose retry succeeds."""

    def __init__(self):
        self.sent = 0
        self.chat = type("Chat", (), {"completions": self})()

    def create(self, **kwargs):
        self.sent += 1
        if self.sent == 1:
            raise TimeoutError("timed out")
        return "response"


def test_every_send_counts_as_a_request_a_timeout_and_its_retry_included(tmp_path):
    class Agent(Quiet):
        def __init__(self, mode, session_id, cwd):
            super().__init__(mode, session_id, cwd)
            self._create_request_openai_client = lambda *a, **k: Client()

        def run_conversation(self, prompt):
            client = self._create_request_openai_client()
            with contextlib.suppress(TimeoutError):
                client.chat.completions.create()
            client.chat.completions.create()
            return {"final_response": "8431", "messages": []}

    record = live.make_runner(lambda m, s, c: send_bound.cap(Agent(m, s, c), 42), tmp_path)(
        {"id": "s-read-port", "class": "short"}, "on")

    assert record["requests"] == 2  # session_api_calls says 1: only the answered send has usage


def test_a_refused_send_past_the_cap_is_not_counted_as_sent():
    agent = Quiet("on", "s", ".")
    agent._create_request_openai_client = lambda *a, **k: Client()
    send_bound.cap(agent, 1)
    client = agent._create_request_openai_client()
    with contextlib.suppress(TimeoutError):
        client.chat.completions.create()
    with contextlib.suppress(send_bound.SendRefused):
        client.chat.completions.create()

    assert send_bound.sent(agent) == 1
