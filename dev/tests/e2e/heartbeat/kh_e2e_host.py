"""A private Hermes for the kanban-heartbeat end-to-end scenarios (Task 9).

``Host(env, settings)`` gives the temporary ``$HOME/.hermes`` a ``plugins/`` folder linking ``heartbeat`` to the
repo's ``heartbeat`` and a config.yaml enabling it with ``plugins.entries.heartbeat.settings``; Hermes's own plugin
manager discovers and loads it as ``hermes_plugins.heartbeat``. ``hermes heartbeat tick`` runs through the
manager's ``_cli_commands`` and ``_attach_plugin_cli_command`` on a stock argparse tree, ``/kanban-ask`` through the
registered command with a stock asker bound around it. The link exists only under tmp_path.
"""

from __future__ import annotations

import argparse
import contextlib
import io
from pathlib import Path

import yaml
from kh_int_world import journal

REPO = Path(__file__).resolve().parents[3]


class Host:
    """The world of kh_int_scenarios.py over the stock plugin loader."""

    def __init__(self, env, settings: dict | None = None):
        import hermes_cli.plugins as host_plugins

        self.env, self.asked = env, []
        plugins = env.hermes_home / "plugins"
        plugins.mkdir(parents=True, exist_ok=True)
        if not (plugins / "heartbeat").is_symlink():
            (plugins / "heartbeat").symlink_to(REPO / "heartbeat", target_is_directory=True)
        config = {"plugins": {"enabled": ["heartbeat"],
                              "entries": {"heartbeat": {"settings": dict(settings or {})}}}}
        (env.hermes_home / "config.yaml").write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
        host_plugins.discover_plugins(force=True)
        self.manager = host_plugins.get_plugin_manager()
        assert "heartbeat" in self.manager._cli_commands, "stock Hermes did not load the heartbeat plugin"
        assert host_plugins.get_plugin_command_handler("kanban-ask") is not None

    def tick(self) -> list[str]:
        """``hermes heartbeat tick`` as stock main.py wires a plugin CLI command; the printed lines."""
        from hermes_cli.main import _attach_plugin_cli_command

        parser = argparse.ArgumentParser(prog="hermes")
        sub = parser.add_subparsers(dest="command")
        for name, info in self.manager._cli_commands.items():
            _attach_plugin_cli_command(sub, {"name": name, **info})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            args = parser.parse_args(["heartbeat", "tick"])
            args.func(args)
        return out.getvalue().splitlines()

    def ask(self, raw: str, *answers: str) -> str:
        """``/kanban-ask <raw>`` through the registered handler; ``answers`` are what the user picks."""
        import hermes_cli.plugins as host_plugins
        from hermes_cli.plugin_choices import bind_asker

        picks = list(answers)

        def asker(question: str, labels: list):
            self.asked.append((question, list(labels)))
            return picks.pop(0) if picks else None

        handler = host_plugins.get_plugin_command_handler("kanban-ask")
        with bind_asker(asker):
            return handler(raw)

    def journal(self, task_id: str | None = None) -> list[tuple]:
        return journal(self.env, task_id)
