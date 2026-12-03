"""Helpers shared by the agents-board tests: the plugin package under a test-only name, the real hook
payloads, and a fake plugin context.

The plugin is imported from its directory (never installed), so the tests exercise exactly the files a
gateway would load, whatever their directory is called.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
PACKAGE = "agents_board_plugin"


def load():
    """The plugin package (``__init__``, ``registry``, ``scrub``), imported once per test process."""
    if PACKAGE in sys.modules:
        return sys.modules[PACKAGE]
    # Structural guard for "no real network in tests": without a token notify.send() returns before it
    # builds a URL, so no test can reach the Bot API even if the developer's shell exported one.
    os.environ.pop("TELEGRAM_BOT_TOKEN", None)
    spec = importlib.util.spec_from_file_location(
        PACKAGE, PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE] = module
    spec.loader.exec_module(module)
    return module


def start_payload(**overrides):
    """The kwargs Hermes passes to subagent_start (delegate_tool.py:396-403)."""
    payload = {"parent_session_id": "sess-parent", "parent_turn_id": "turn-1", "parent_subagent_id": None,
               "child_session_id": "sess-child", "child_subagent_id": "sub-1", "child_role": "leaf",
               "child_goal": "Refactor the parser and run its tests"}
    payload.update(overrides)
    return payload


def stop_payload(**overrides):
    """The kwargs Hermes passes to subagent_stop (delegate_tool_results.py:381-389)."""
    payload = {"parent_session_id": "sess-parent", "parent_turn_id": "turn-1", "child_session_id": "sess-child",
               "child_role": "leaf", "child_summary": "Done: the parser is refactored and its tests pass",
               "child_status": "completed", "tool_call_history": [], "duration_ms": 1234}
    payload.update(overrides)
    return payload


def provider_receipt(hooks, turn_id, block):
    """The native lifecycle for a confirmed provider request including the inbox block."""
    request_id = turn_id + ":api:1"
    hooks.pre_api_request(turn_id=turn_id, api_request_id=request_id,
                          request_messages=[{"role": "user", "content": block}])
    hooks.post_api_request(turn_id=turn_id, api_request_id=request_id)
    return hooks.post_llm_call(turn_id=turn_id)


class FakeCtx:
    """The plugin context surface ``register()`` touches.

    ``settings`` stands in for ``plugins.entries.agents-board.settings``: ``get_config(key, default)``
    is the real reader (``hermes_cli/plugins_context.py:75``), so a test can hand the plugin its
    notify block exactly the way a gateway would.
    """

    profile_name = "default"

    def __init__(self, settings=None):
        self.hooks = []
        self.middleware = []
        self.tools = []
        self.settings = dict(settings or {})

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def session_surface(self):
        return "cli"

    def register_hook(self, name, callback):
        self.hooks.append((name, callback))

    def register_middleware(self, kind, callback):
        self.middleware.append((kind, callback))

    def register_tool(self, **kwargs):
        self.tools.append(kwargs)
