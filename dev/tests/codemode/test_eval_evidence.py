"""Per-attempt evidence (AGR-103): what the model called, what came back, what it answered and why the
attempt was or was not accepted, scrubbed and capped, kept in the run record and in the report."""

from __future__ import annotations

import json

from codemode.eval import evidence, live, run_eval

SECRET = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"
FIELDS = {"tool_calls", "tool_calls_total", "requests", "fresh_tokens", "cached_tokens", "cost", "seconds",
          "final_answer", "accepted", "reason"}
RECORD = {"accepted": True, "fresh_tokens": 7, "cached_tokens": 3, "cost": 0.5, "seconds": 1.5, "calls": 2,
          "requests": 4}


def conversation(count, results=None):
    calls = [{"id": "c%d" % i, "function": {"name": "read_file", "arguments": '{"path": "f%d"}' % i}}
             for i in range(count)]
    tools = [{"role": "tool", "tool_call_id": "c%d" % i, "content": (results or {}).get(i, '{"content": "ok"}')}
             for i in range(count)]
    return [{"role": "assistant", "tool_calls": calls}, *tools]


def test_an_attempt_has_every_evidence_field_and_the_failed_flag_of_each_call():
    messages = conversation(3, {1: '{"error": "no such file"}'})

    item = evidence.build(messages, {"c2": "read_file"}, RECORD, "The answer is 42.", True, None)

    assert set(item) == FIELDS
    assert [c["failed"] for c in item["tool_calls"]] == [False, True, True]
    assert item["tool_calls"][0] == {"name": "read_file", "args_head": '{"path": "f0"}',
                                     "result_head": '{"content": "ok"}', "failed": False}
    assert (item["requests"], item["fresh_tokens"], item["cached_tokens"], item["cost"], item["seconds"]) == \
        (4, 7, 3, 0.5, 1.5)
    assert item["final_answer"] == "The answer is 42." and item["accepted"] and item["reason"] == "accepted"


def test_tool_calls_are_capped_at_forty_with_the_total_and_heads_at_two_hundred_chars():
    messages = conversation(45, {0: "x" * 900})

    item = evidence.build(messages, {}, RECORD, "y" * 900, True, None)

    assert len(item["tool_calls"]) == 40 and item["tool_calls_total"] == 45
    assert len(item["tool_calls"][0]["result_head"]) == 200 and len(item["final_answer"]) == 500


def test_a_planted_secret_is_scrubbed_from_every_text_field():
    messages = conversation(1, {0: "token " + SECRET})
    messages[0]["tool_calls"][0]["function"]["arguments"] = '{"auth": "%s"}' % SECRET

    item = evidence.build(messages, {}, RECORD, "key " + SECRET, False, "the run failed: " + SECRET)

    assert SECRET not in json.dumps(item) and item["reason"].startswith("the run failed")


def test_a_secret_written_by_write_file_is_scrubbed_from_the_args_head():
    content = "[db]\nhost=db1\npassword=samplevalue42\n"
    messages = conversation(1)
    messages[0]["tool_calls"][0]["function"] = {"name": "write_file", "arguments": json.dumps(
        {"path": "service.ini", "content": content})}
    messages[1]["content"] = json.dumps({"content": content})

    item = evidence.build(messages, {}, RECORD, "done", True, None)

    call = item["tool_calls"][0]
    assert "samplevalue42" not in json.dumps(item) and "service.ini" in call["args_head"]
    assert "samplevalue42" not in call["result_head"]


def test_a_credential_field_in_the_args_is_masked_whole_and_a_plain_text_result_is_scrubbed():
    messages = conversation(1, {0: "password=samplevalue42\n"})
    messages[0]["tool_calls"][0]["function"]["arguments"] = json.dumps({"path": "a", "api_key": "plain-short"})

    item = evidence.build(messages, {}, RECORD, "", True, None)

    assert "plain-short" not in json.dumps(item) and "samplevalue42" not in json.dumps(item)


def test_the_reason_is_the_error_text_accepted_or_check_returned_false():
    reasons = [evidence.build([], {}, RECORD, "", accepted, error)["reason"]
               for accepted, error in ((True, None), (False, None), (False, "the run failed: boom"))]

    assert reasons == ["accepted", "check returned false", "the run failed: boom"]


def test_a_cost_the_route_does_not_price_stays_unknown():
    assert evidence.build([], {}, {**RECORD, "cost": None}, "", True, None)["cost"] is None


class Agent:
    session_api_calls, session_input_tokens, session_cache_write_tokens = 3, 10, 5
    session_cache_read_tokens, session_cost_status, session_estimated_cost_usd = 2, "estimated", 0.0

    def __init__(self, mode, session_id, cwd):
        self.session_id = session_id

    def run_conversation(self, prompt):
        return {"final_response": "8431", "messages": conversation(2, {1: '{"error": "boom"}'})}


def test_the_live_runner_keeps_the_evidence_and_run_eval_lists_the_attempts(tmp_path):
    runner = live.make_runner(Agent, tmp_path)

    report = run_eval([{"id": "s-read-port", "class": "short"}], runner, repeats=2)

    attempts = report["attempts"]
    assert len(attempts) == 4 and {(a["task"], a["mode"], a["rep"]) for a in attempts} == {
        ("s-read-port", mode, rep) for mode in ("direct", "on") for rep in (0, 1)}
    first = attempts[0]
    assert FIELDS <= set(first) and first["accepted"] and first["fresh_tokens"] == 15 and first["requests"] == 3
    assert first["tool_calls_total"] == 2 and first["tool_calls"][1]["failed"] is True
    json.dumps(report)  # the report is JSON as it is


def test_a_crashed_attempt_keeps_its_error_as_the_reason(tmp_path):
    class Broken(Agent):
        def run_conversation(self, prompt):
            raise RuntimeError("provider unreachable")

    record = live.make_runner(Broken, tmp_path)({"id": "s-read-port", "class": "short"}, "on")

    assert record["evidence"]["accepted"] is False and "provider unreachable" in record["evidence"]["reason"]
    assert record["evidence"]["tool_calls"] == [] and record["evidence"]["final_answer"] == ""


def test_a_runner_without_evidence_gives_no_attempts():
    runner = lambda task, mode: {**RECORD}  # noqa: E731

    assert run_eval([{"id": "t", "class": "short"}], runner, repeats=1)["attempts"] == []


def test_a_turn_stock_returns_as_failed_or_partial_is_a_failure_and_a_clean_one_is_not():
    assert evidence.turn_failure({"final_response": "x"}) is None
    assert evidence.turn_failure({"partial": True, "error": "rate limit"}) == "the turn did not complete: rate limit"
    assert evidence.model_calls(conversation(3)) == 3
