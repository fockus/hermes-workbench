"""cache-monitor: log the prompt-cache share per request and name the part that broke the prefix."""
import importlib.util
import json
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1] / "cache-monitor" / "__init__.py"


class Host:
    def __init__(self):
        self.hooks = {}

    def register_hook(self, name, callback, **kwargs):
        self.hooks[name] = callback


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    spec = importlib.util.spec_from_file_location("cache_monitor_plugin", PLUGIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    host = Host()
    module.register(host)
    return host, tmp_path / "logs" / "cache-monitor.jsonl"


def call(host, rid, request, cached, prompt, session="s1", system_prompt=None):
    host.hooks["pre_api_request"](session_id=session, api_request_id=rid, model="m", request=request,
                                  system_prompt=system_prompt)
    host.hooks["post_api_request"](session_id=session, api_request_id=rid, model="m",
                                   usage={"prompt_tokens": prompt, "cache_read_tokens": cached})


def rows(log):
    return [json.loads(line) for line in log.read_text().splitlines()]


def test_append_only_request_reports_no_break(monitor):
    host, log = monitor
    base = {"instructions": "sys", "tools": [{"name": "a"}], "input": [{"role": "user", "content": "hi"}]}
    call(host, "r1", base, 0, 1000)
    call(host, "r2", {**base, "input": base["input"] + [{"role": "assistant", "content": "ok"}]}, 900, 1100)
    first, second = rows(log)
    assert first["break"] == "first_request"
    assert second["break"] is None and second["cache_share"] == round(900 / 1100, 3)


def test_changed_instructions_tools_or_history_are_named(monitor):
    host, log = monitor
    base = {"instructions": "sys", "tools": [{"name": "a"}], "input": [{"role": "user", "content": "hi"}, {"c": 2}]}
    call(host, "r1", base, 0, 1000)
    call(host, "r2", {**base, "instructions": "sys v2"}, 0, 1000)
    call(host, "r3", {**base, "instructions": "sys v2", "tools": [{"name": "b"}]}, 0, 1000)
    call(host, "r4", {**base, "instructions": "sys v2", "tools": [{"name": "b"}],
                      "input": [{"role": "user", "content": "hi"}, {"c": 3}]}, 0, 1000)
    assert [r["break"] for r in rows(log)][1:] == ["instructions", "tools", "input[1]"]


def test_sessions_are_tracked_separately_and_bad_payloads_are_ignored(monitor):
    host, log = monitor
    base = {"instructions": "sys", "input": []}
    call(host, "r1", base, 0, 100, session="a")
    call(host, "r2", base, 0, 100, session="b")
    host.hooks["pre_api_request"](session_id="a", api_request_id="r3", request=None)
    host.hooks["post_api_request"](session_id="a", api_request_id="r3", usage=None)
    assert [r["break"] for r in rows(log)] == ["first_request", "first_request"]


def test_changed_top_level_request_field_is_named(monitor):
    host, log = monitor
    base = {"instructions": "sys", "input": [], "prompt_cache_key": "k1", "model": "m"}
    call(host, "r1", base, 0, 100)
    call(host, "r2", {**base, "prompt_cache_key": "k2"}, 0, 100)
    assert rows(log)[1]["break"] == "field:prompt_cache_key"


def test_payload_wrapped_in_body_is_unwrapped(monitor):
    host, log = monitor
    base = {"instructions": "sys", "input": [{"a": 1}]}
    call(host, "r1", {"body": base, "url": "u"}, 0, 100)
    call(host, "r2", {"body": {**base, "input": [{"a": 2}]}, "url": "u"}, 0, 100)
    assert rows(log)[1]["break"] == "input[0]"


def test_full_system_prompt_change_is_located(monitor):
    host, log = monitor
    base = {"instructions": "x" * 8000, "input": []}
    prompt = "A" * 30000 + "time 10:00" + "B" * 100
    call(host, "r1", base, 0, 100, system_prompt=prompt)
    call(host, "r2", base, 0, 100, system_prompt=prompt.replace("10:00", "10:01"))
    row = rows(log)[1]
    assert row["break"] == "system_prompt@30009"
    assert "10:01" not in json.dumps(row) and len(row["break_context"]) == 16  # hash only by default
    assert log.stat().st_mode & 0o777 == 0o600


def test_raw_break_context_only_with_debug_opt_in(monitor, monkeypatch):
    host, log = monitor
    monkeypatch.setenv("CACHE_MONITOR_DEBUG", "1")
    base = {"instructions": "x", "input": []}
    call(host, "r1", base, 0, 100, system_prompt="A" * 100 + "10:00")
    call(host, "r2", base, 0, 100, system_prompt="A" * 100 + "10:01")
    assert "10:01" in rows(log)[1]["break_context"]
