"""A private Hermes for the compaction-quality end-to-end scenarios.

``hermes_home`` builds a temporary ``HERMES_HOME`` (set in-process only) whose ``plugins/`` folder
links the repo's ``compaction/plugin`` and ``keep-going`` and whose config enables them; Hermes's
own plugin manager then discovers and loads them as ``hermes_plugins.<slug>``. Agents are real
in-process ``AIAgent``s whose main model is a local OpenAI-compatible endpoint. The live
``~/.hermes`` is never read for plugins nor written.
"""
import itertools
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
_CALL_IDS = itertools.count(1)  # tool-call ids stay unique across every scripted turn
PLUGINS = {"compaction": REPO / "compaction" / "plugin", "keep-going": REPO / "keep-going"}
# The flash retry route; no session-title side calls (they would go to a real provider).
AUXILIARY = ("auxiliary:\n  goal_judge:\n    provider: opencode-go\n    model: deepseek-v4.1-flash\n"
             "  title_generation:\n    enabled: false\n")
SUMMARY = ("## Goal\nport the parser\n## Constraints & Preferences\nno new deps\n## Key Decisions\nkeep stock\n"
           "## Current Work\nreading the parts\n## Next Step\nwrite the report file first\n")


def hermes_home(monkeypatch, tmp_path, config="", context_length=64_000, plugin_entries=""):
    """A home with both plugins installed and enabled and ``context.engine: quality``; plugins loaded.
    ``plugin_entries``: YAML lines under ``plugins.entries`` (plugin settings), indented four spaces."""
    import hermes_cli.plugins as host_plugins

    home = tmp_path / "hermes"
    (home / "plugins").mkdir(parents=True)
    for slug, folder in PLUGINS.items():
        (home / "plugins" / slug).symlink_to(folder, target_is_directory=True)
    (home / "config.yaml").write_text(
        "model:\n  context_length: %d\ncontext:\n  engine: quality\nplugins:\n  enabled:\n    - compaction\n"
        "    - keep-going\n%s%s%s" % (context_length, "  entries:\n" + plugin_entries if plugin_entries else "",
                                     AUXILIARY, config))
    monkeypatch.setenv("HERMES_HOME", str(home))
    host_plugins._reset_plugin_managers_for_tests()
    host_plugins.discover_plugins(force=True)
    return home


def loaded_module(slug, sub=""):
    """The module Hermes itself loaded for plugin ``slug`` (plus ``.sub``), not a repo import.
    Looked up through the plugin manager: its ``sys.modules`` name can carry a per-home suffix."""
    import sys

    import hermes_cli.plugins as host_plugins

    name = host_plugins.get_plugin_manager()._plugins[slug].module.__name__
    return sys.modules[name + ("." + sub if sub else "")]


def new_agent(provider, session_id, toolsets=("file", "terminal"), **kwargs):
    from run_agent import AIAgent

    options = dict(enabled_toolsets=list(toolsets), max_iterations=40, quiet_mode=True, skip_context_files=True,
                   skip_memory=True, skip_background_review=True, platform="cli", session_id=session_id)
    options.update(kwargs)
    return AIAgent(**provider.agent_kwargs(), **options)


def big_files(folder, count, chars=40_000):
    """``count`` files of ``chars`` characters, each opening with a ``CODE:`` line."""
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for i in range(1, count + 1):
        path = folder / ("part%d.log" % i)
        path.write_text("CODE: P-%d\n" % i + "".join("row %05d of part %d\n" % (n, i) for n in range(chars // 20)))
        paths.append(path)
    return paths


def terminal_json(messages, needle):
    """The JSON of the tool result whose content holds ``needle`` (None when absent)."""
    for m in messages:
        if m.get("role") == "tool" and needle in str(m.get("content")):
            try:
                return json.loads(m["content"])
            except ValueError:
                return {"raw": m["content"]}
    return None


def scripted(steps):
    """A main-model policy answering task turns with ``steps`` in order (a dict, or a callable of the
    request messages); after the last step it ends the turn. Host side requests get a plain reply."""
    from cq_fake_provider import tool_call

    queue = list(steps)

    def policy(messages):
        if not any(m.get("role") == "user" for m in messages):
            return {"content": "ok"}
        if not queue:
            return {"content": "done"}
        step = queue.pop(0)
        step = step(messages) if callable(step) else step
        if "tool" in step:
            return {"tool_calls": [tool_call("c%d" % next(_CALL_IDS), step["tool"], step["args"])]}
        return step

    return policy
