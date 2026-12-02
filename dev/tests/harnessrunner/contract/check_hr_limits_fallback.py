"""Contract checker hr_limits_fallback — REQ-015 cross-family fallback on a usage limit, REQ-016 pause
until the reported reset, REQ-017 jittered 5-15 min backoff on 429, REQ-018 unknown errors fail
normally, REQ-010 a subscription limit never falls back to a paid API."""

import hr_checks_policy as checks
import hr_checks_run as run_checks
import hr_contract_probe as probe
from hr_contract_support import Sandbox, reap, report

RESET_IN = 3600


def runner_with_clock(req):
    clock = probe.FakeClock()
    return probe.make_runner(req, clock=clock.clock, sleep=clock.sleep), clock


def test_hr_limits_fallback_reviewer_moves_to_a_different_family(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.profile("codex", 'models:\n  gpt-a: gpt-a\n  gpt-b: gpt-b\nfallback_chain:\n  - "claude-code:opus"\n'
                        '  - "codex:gpt-b"\n')
    sb.configure("codex", runs=[{"error": "usage_limit"}, {}])
    try:
        runner, _ = runner_with_clock("REQ-015")
        runner.run_step(probe.make_spec(sb, "REQ-015", task_id="t-exec", role="executor"))
        executor_calls = len(sb.calls("claude"))
        result = runner.run_step(probe.make_spec(sb, "REQ-015", task_id="t-review", role="reviewer",
                                                 harness="codex", model="gpt-a"))
    finally:
        reap(sb)
    seq = sorted([(c["t"], "codex", c["argv"]) for c in sb.calls("codex")]
                 + [(c["t"], "claude-code", c["argv"]) for c in sb.calls("claude")[executor_calls:]])
    report(checks.check_cross_family([(h, a) for _, h, a in seq], probe.as_dict(result), "claude-code", "gpt-b"))


def test_hr_limits_fallback_exhausted_chain_pauses_until_reset(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.profile("claude-code", "fallback_chain: []\n")
    try:
        runner, clock = runner_with_clock("REQ-016")
        sb.configure("claude", runs=[{"error": "usage_limit", "resets_at": int(clock.now) + RESET_IN}, {}])
        result = runner.run_step(probe.make_spec(sb, "REQ-016", task_id="t-pause"))
    finally:
        reap(sb)
    calls = sb.calls("claude")
    resumed = len(calls) == 2 and run_checks.resumed_with("claude-code", calls[1]["argv"], calls[0]["session"])
    report(checks.check_pause(clock.sleeps, RESET_IN, resumed, result.exit_status))


def test_hr_limits_fallback_rate_limit_backs_off_5_to_15_minutes(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.profile("codex", "fallback_chain: []\n")
    sb.configure("codex", runs=[{"error": "rate_limit"}, {}])
    try:
        runner, clock = runner_with_clock("REQ-017")
        result = runner.run_step(probe.make_spec(sb, "REQ-017", task_id="t-429", harness="codex"))
    finally:
        reap(sb)
    report(checks.check_backoff(clock.sleeps, len(sb.calls("codex")) == 2, result.exit_status))


def test_hr_limits_fallback_unknown_error_is_a_normal_failure(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.configure("codex", runs=[{"error": "unknown"}, {}])
    try:
        runner, clock = runner_with_clock("REQ-018")
        result = runner.run_step(probe.make_spec(sb, "REQ-018", task_id="t-unknown", harness="codex"))
    finally:
        reap(sb)
    report(checks.check_unknown_error(clock.sleeps, len(sb.calls("codex")), probe.as_dict(result)))


def test_hr_limits_fallback_never_falls_back_to_a_paid_api(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.profile("claude-code", 'fallback_chain:\n  - "pi:deepseek/deepseek-chat"\n')
    sb.profile("pi", "paid_api_allowlist:\n  - deepseek\n")
    try:
        runner, clock = runner_with_clock("REQ-010")
        sb.configure("claude", runs=[{"error": "usage_limit", "resets_at": int(clock.now) + 60}, {}])
        result = runner.run_step(probe.make_spec(sb, "REQ-010", task_id="t-nopaid"))
    finally:
        reap(sb)
    report(checks.check_no_paid_fallback(len(sb.calls("pi")), probe.as_dict(result)))
