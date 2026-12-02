"""Every session hook codemode registers takes the keyword arguments Hermes passes (stock payloads:
hermes_cli/hooks.py, hermes_state_common.py, gateway/run_shutdown_session_end.py); a TypeError there
means the pool is never warmed or closed."""

import json
import time

import pytest
from cm_fakes import FakeContext

import codemode

STOCK_KWARGS = {
    "on_session_start": {"session_id": "hk-s", "platform": "cli", "model": "gpt-4"},
    "on_session_finalize": {"session_id": "hk-s", "platform": "cli"},
    "on_session_reset": {"session_id": "hk-s", "platform": "cli"},
    "on_session_delete": {"session_id": "hk-s", "reason": "delete", "profile": "default",
                          "deleted_ids": ["hk-s", "hk-t"], "sessions_dir": "/tmp/sessions"},
}


@pytest.fixture
def plugged(hermes, monty, monkeypatch):
    import toolsets

    monkeypatch.setattr(toolsets, "_HERMES_CORE_TOOLS", list(toolsets._HERMES_CORE_TOOLS))
    ctx = FakeContext()
    codemode.register(ctx)
    yield ctx
    for callback in ctx.unload:
        callback()


def test_every_registered_session_hook_is_covered_by_the_stock_kwargs(plugged):
    assert {name for name, _ in plugged.hooks} == set(STOCK_KWARGS)


@pytest.mark.parametrize("hook", sorted(STOCK_KWARGS))
def test_a_session_hook_called_with_the_stock_kwargs_does_not_raise(plugged, hook):
    callbacks = [cb for name, cb in plugged.hooks if name == hook]
    assert callbacks

    for callback in callbacks:
        callback(**STOCK_KWARGS[hook])


def test_session_start_with_the_stock_kwargs_opens_the_pool(plugged):
    runtime = plugged.tools["codemode"]["handler"].__self__
    for name, callback in plugged.hooks:
        if name == "on_session_start":
            callback(**STOCK_KWARGS[name])

    deadline = time.monotonic() + 30
    while not runtime.is_open and time.monotonic() < deadline:
        time.sleep(0.05)
    assert runtime.is_open


@pytest.mark.parametrize("hook", ["on_session_finalize", "on_session_reset", "on_session_delete"])
def test_a_session_end_hook_with_the_stock_kwargs_closes_that_session_repl(plugged, hook):
    handler = plugged.tools["codemode"]["handler"]
    handler({"code": "x = 41"}, session_id="hk-s")
    handler({"code": "x = 41"}, session_id="hk-other")

    for name, callback in plugged.hooks:
        if name == hook:
            callback(**STOCK_KWARGS[hook])

    ended = json.loads(handler({"code": "x + 1"}, session_id="hk-s"))
    kept = json.loads(handler({"code": "x + 1"}, session_id="hk-other"))
    assert ended["error"] and "x" in ended["error"]
    assert kept["result_json"] == "42"
