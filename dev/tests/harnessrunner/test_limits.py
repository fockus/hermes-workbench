"""Limits, fallback and pause (REQ-015 … REQ-018, and REQ-009/REQ-010 on the same fallback walk), driven
through the public Runner with an injected fake clock against fakes replaying the recorded limit streams.
The Claude and Codex texts are the recorded ones (SPIKE.md); the Pi texts are synthetic (SPIKE.md: no
Pi provider was logged in), and so is `unknown_error_stream`."""

import calendar
import json
import os
import time
from pathlib import Path

import pytest
from hr_fakes import FIXTURES
from hr_steps import FakeClock, make_spec, opt, unknown_error_stream

from harnessrunner import limits
from harnessrunner.api import Runner
from harnessrunner.profiles import load_profile

CLAUDE_RESET = 1795240800  # resetsAt of the recorded rate_limit_event in claude/usage_limit.jsonl
CODEX_RESET = time.mktime(time.strptime("Nov 21, 2026 3:15 PM", "%b %d, %Y %I:%M %p"))  # local time


def layer(harness: str, text: str) -> None:
    path = Path(os.environ["HERMES_HOME"]) / "harness" / (harness + ".yaml")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def failure_text(name: str, stream: str) -> str:
    for line in (FIXTURES / "streams" / name / (stream + ".jsonl")).read_text().splitlines():
        event = json.loads(line)
        if event.get("type") == "result":
            return event["result"]
        if event.get("type") in ("turn.failed", "turn_end"):
            return (event.get("error") or {}).get("message") or event["message"]["errorMessage"]
    raise AssertionError("no failure text in %s/%s" % (name, stream))


@pytest.mark.parametrize("name, harness, stream, kind", [
    ("claude", "claude-code", "usage_limit", limits.USAGE), ("claude", "claude-code", "rate_limit_429", limits.RATE),
    ("codex", "codex", "usage_limit", limits.USAGE), ("codex", "codex", "rate_limit_429", limits.RATE),
    ("pi", "pi", "usage_limit", limits.USAGE), ("pi", "pi", "rate_limit_429", limits.RATE)])
def test_profile_patterns_classify_the_recorded_limit_texts(name, harness, stream, kind):
    failure = limits.classify(load_profile(harness), failure_text(name, stream), None, CLAUDE_RESET - 7200)

    assert failure.kind == kind


def test_an_unmatched_error_text_is_another_failure():
    failure = limits.classify(load_profile("codex"), "stream disconnected: internal server error", None, 0)

    assert failure == limits.Failure(limits.OTHER)


def test_reset_times_come_from_the_reported_texts():
    now = calendar.timegm((2026, 11, 21, 10, 0, 0))

    codex = limits.classify(load_profile("codex"), failure_text("codex", "usage_limit"), None, now)
    claude = limits.classify(load_profile("claude-code"), failure_text("claude", "usage_limit"), None, now)
    pi = limits.classify(load_profile("pi"), failure_text("pi", "usage_limit"), None, now)

    assert codex.resets_at == CODEX_RESET
    assert claude.resets_at == calendar.timegm((2026, 11, 21, 15, 0, 0))  # "resets 3pm (UTC)", later today
    assert pi.resets_at == calendar.timegm((2026, 11, 21, 15, 0, 0))


def test_reviewer_on_a_usage_limit_moves_to_the_next_model_of_another_family(fake_bin, tmp_path):
    fake_bin.install("claude")
    fake_bin.install("codex", runs=[{"stream": "usage_limit"}, {}])
    layer("codex", 'fallback_chain:\n  - "claude-code:opus"\n  - "codex:gpt-b"\n')
    clock = FakeClock(CODEX_RESET - 3600)
    runner = Runner(clock=clock.clock, sleep=clock.sleep)
    runner.run_step(make_spec(tmp_path, task_id="t-exec", role="executor"))

    result = runner.run_step(make_spec(tmp_path, task_id="t-review", role="reviewer", harness="codex", model="gpt-a"))

    assert len(fake_bin.runs("claude")) == 1  # the executor only: claude-code:opus was skipped
    [first, second] = fake_bin.runs("codex")
    assert (opt(first["argv"], "-m"), opt(second["argv"], "-m")) == ("gpt-a", "gpt-b")
    assert (result.harness, result.model, result.fallback_used, result.exit_status) == (
        "codex", "gpt-b", "codex:gpt-b", 0)
    assert clock.sleeps == []


def test_an_executor_on_a_usage_limit_may_move_to_any_family(fake_bin, tmp_path):
    fake_bin.install("claude", runs=[{"stream": "usage_limit"}])
    fake_bin.install("codex")
    layer("claude-code", 'fallback_chain:\n  - "codex:gpt-5.6-sol"\n')

    clock = FakeClock(CLAUDE_RESET - 3600)

    result = Runner(clock=clock.clock, sleep=clock.sleep).run_step(make_spec(tmp_path))

    assert (result.harness, result.model, result.fallback_used, result.exit_status) == (
        "codex", "gpt-5.6-sol", "codex:gpt-5.6-sol", 0)
    assert len(fake_bin.runs("codex")) == 1


def test_an_exhausted_chain_pauses_until_the_reported_reset_and_resumes_the_session(fake_bin, tmp_path):
    fake_bin.install("claude", runs=[{"stream": "usage_limit"}, {}])
    clock = FakeClock(CLAUDE_RESET - 3600)

    result = Runner(clock=clock.clock, sleep=clock.sleep).run_step(make_spec(tmp_path))

    [first, second] = fake_bin.runs("claude")
    assert opt(second["argv"], "--resume") == opt(first["argv"], "--session-id")
    assert 3600 <= sum(clock.sleeps) <= 3600 + limits.RESET_MARGIN and clock.now >= CLAUDE_RESET
    assert result.exit_status == 0 and result.session_id == opt(first["argv"], "--session-id")


def test_when_the_next_model_is_limited_too_the_step_pauses_and_resumes_its_first_session(fake_bin, tmp_path):
    fake_bin.install("codex", runs=[{"stream": "usage_limit"}, {"stream": "usage_limit"}, {}])
    layer("codex", 'fallback_chain:\n  - "codex:gpt-b"\n')
    clock = FakeClock(CODEX_RESET - 7200)

    result = Runner(clock=clock.clock, sleep=clock.sleep).run_step(make_spec(tmp_path, harness="codex",
                                                                             model="gpt-a"))

    first, second, third = fake_bin.runs("codex")
    assert (opt(first["argv"], "-m"), opt(second["argv"], "-m"), opt(third["argv"], "-m")) == ("gpt-a", "gpt-b",
                                                                                               "gpt-a")
    assert third["argv"][:2] == ["exec", "resume"]
    assert 7200 <= sum(clock.sleeps) <= 7200 + limits.RESET_MARGIN
    assert (result.exit_status, result.model, result.fallback_used) == (0, "gpt-a", None)


@pytest.mark.parametrize("name, harness", [("claude", "claude-code"), ("codex", "codex")])
def test_a_rate_limit_retries_after_a_jittered_backoff_of_5_to_15_minutes(fake_bin, tmp_path, name, harness):
    fake_bin.install(name, runs=[{"stream": "rate_limit_429"}, {}])
    clock = FakeClock(CLAUDE_RESET)

    result = Runner(clock=clock.clock, sleep=clock.sleep).run_step(make_spec(tmp_path, harness=harness))

    assert len(fake_bin.runs(name)) == 2 and result.exit_status == 0
    assert 300 <= sum(clock.sleeps) <= 900


def test_an_unknown_error_fails_the_step_without_waiting_or_falling_back(fake_bin, tmp_path):
    fake_bin.install("codex", runs=[{"stream": unknown_error_stream(tmp_path)}, {}])
    fake_bin.install("claude")
    layer("codex", 'fallback_chain:\n  - "claude-code:opus"\n')
    clock = FakeClock(CLAUDE_RESET)

    result = Runner(clock=clock.clock, sleep=clock.sleep).run_step(make_spec(tmp_path, harness="codex"))

    assert result.exit_status != 0 and "internal server error" in result.reply
    assert (len(fake_bin.runs("codex")), fake_bin.runs("claude"), clock.sleeps) == (1, [], [])
    assert result.fallback_used is None


@pytest.mark.parametrize("entry, provider", [("deepseek/deepseek-chat", "deepseek"), ("kimi", "moonshotai")])
def test_no_step_falls_back_to_an_allowlisted_paid_provider(fake_bin, tmp_path, entry, provider):
    fake_bin.install("claude", runs=[{"stream": "usage_limit"}, {}])
    fake_bin.install("pi")
    layer("claude-code", 'fallback_chain:\n  - "pi:%s"\n' % entry)  # an alias resolves only later, in prepare
    layer("pi", "paid_api_allowlist:\n  - %s\n" % provider)
    clock = FakeClock(CLAUDE_RESET - 60)

    result = Runner(clock=clock.clock, sleep=clock.sleep).run_step(make_spec(tmp_path))

    assert fake_bin.log("pi") == []
    assert (result.harness, result.auth_method, result.fallback_used, result.exit_status) == (
        "claude-code", "claude.ai", None, 0)


def test_a_refused_login_routes_the_role_along_its_fallback_chain(fake_bin, tmp_path):
    fake_bin.install("claude", auth={"loggedIn": True, "authMethod": "apiKey"})
    fake_bin.install("codex")
    layer("claude-code", 'fallback_chain:\n  - "codex:gpt-5.6-sol"\n')

    result = Runner().run_step(make_spec(tmp_path))

    assert fake_bin.runs("claude") == [] and len(fake_bin.runs("codex")) == 1
    assert (result.harness, result.fallback_used, result.exit_status) == ("codex", "codex:gpt-5.6-sol", 0)


def test_stop_during_a_pause_ends_the_step(fake_bin, tmp_path):
    fake_bin.install("claude", runs=[{"stream": "usage_limit"}, {}])
    clock = FakeClock(CLAUDE_RESET - 3600)
    runner = None

    def sleep_then_stop(seconds):
        clock.sleep(seconds)
        runner.stop("t-step")

    runner = Runner(clock=clock.clock, sleep=sleep_then_stop)
    result = runner.run_step(make_spec(tmp_path))

    assert result.exit_status == 143 and len(fake_bin.runs("claude")) == 1
