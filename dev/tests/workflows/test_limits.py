"""Limits and budget policy (Task 8: REQ-017, 019, 020, 021, 022, 031)."""

import re
from pathlib import Path

import pytest

from workflows import limits

MAIN = Path(__file__).resolve().parents[2] / "workflows" / "runner" / "main.mjs"


@pytest.mark.parametrize("kwargs, want", [
    ({"cpus": 10}, 8), ({"cpus": 32}, 16), ({"cpus": 2}, 1), ({"cpus": 1}, 1),
    ({"configured": 4, "cpus": 32}, 4), ({"cpus": 32, "limiter_cap": 5}, 5),
    ({"configured": 12, "cpus": 32, "limiter_cap": 5}, 5),
    ({"configured": 0, "cpus": 32, "limiter_cap": 8}, 1),
])
def test_concurrency(kwargs, want):
    assert limits.concurrency(**kwargs) == want


def test_concurrency_defaults_to_this_host(monkeypatch):
    monkeypatch.setattr(limits.os, "cpu_count", lambda: 10)
    assert limits.concurrency() == 8


def test_runner_limits_keys_are_the_ones_main_mjs_reads():
    header = MAIN.read_text(encoding="utf-8").split("import ", 1)[0]
    out = limits.runner_limits(6)
    assert out == {"concurrency": 6, "agents": 1000, "items": 4096, "nested": 256}
    for key in out:
        assert re.search(r'"%s"\?: int' % key, header), key


def test_script_size_cap_and_agent_timeout():
    assert limits.script_too_large("x" * (512 * 1024)) is None
    line = limits.script_too_large("x" * (512 * 1024 + 1))
    assert line and "512" in line and "\n" not in line
    assert limits.script_too_large("é" * (256 * 1024 + 1)) is not None  # bytes, not characters
    assert limits.AGENT_TIMEOUT == 1800


def test_unanswered_30_agent_plan_is_cut_to_10_and_logs_the_dropped():
    labels = ["fan-%d" % n for n in range(30)]
    kept, dropped, line = limits.cut(labels)
    assert kept == labels[:10] and dropped == labels[10:]
    assert "20" in line and re.search(r"drop|cut", line, re.I)
    assert all(label in line for label in dropped)


def test_cut_within_guideline_drops_nothing():
    kept, dropped, line = limits.cut(["a", "b"])
    assert kept == ["a", "b"] and dropped == [] and line == ""


@pytest.mark.parametrize("text, param, want", [
    ("use a workflow +500k", None, 500000), ("+1.5m please", None, 1500000), ("+20000", None, 20000),
    ("+2M", None, 2000000), ("use a workflow +500k", 7000, 7000), ("use a workflow", None, None),
    ("", None, None), ("a+500k", None, None),
    ("use a workflow +1,500,000", None, 1500000), ("+1,5m", None, None),
])
def test_budget_total(text, param, want):
    assert limits.budget_total(text, param) == want


@pytest.mark.parametrize("agents, tokens, warns", [
    (26, 0, True), (0, 1_600_000, True), (25, 0, False), (0, 1_500_000, False), (25, 1_500_000, False),
])
def test_large_warning(agents, tokens, warns):
    line = limits.large_warning(agents, tokens)
    assert (line is not None) == warns
    if warns:
        assert "large" in line.lower() and "\n" not in line


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_idle_watch_expires_at_30_minutes_and_touch_resets():
    clock = Clock()
    watch = limits.IdleWatch(clock=clock)
    clock.now = 29 * 60 + 59
    assert not watch.expired()
    watch.touch()
    clock.now += 29 * 60 + 59
    assert not watch.expired()
    clock.now += 1
    assert watch.expired()
    assert watch.reason() == "stopped: no agent call for 30 minutes"


def test_idle_watch_reads_the_clock_at_call_time(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(limits.time, "monotonic", lambda: now[0])
    watch = limits.IdleWatch(limit=10)
    now[0] = 110.0
    assert watch.expired()
