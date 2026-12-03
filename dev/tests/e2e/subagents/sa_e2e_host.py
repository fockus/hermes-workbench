"""A private Hermes for the hermes-subagents end-to-end scenarios (Task 16).

``install`` gives the temporary Hermes home a ``plugins/`` folder linking ``subagents`` to the repo's package (only
under tmp_path), enabled in its config.yaml with ``delegation.backend: subagents``. ``Host`` lets Hermes's own plugin
manager discover and load it (as ``hermes_plugins.subagents``) and drives it the way stock does: tool-call directives
through ``_get_pre_tool_call_directive_details``, hooks through ``invoke_hook``, tools through the registry, commands
through the registered handlers, the CLI through ``_attach_plugin_cli_command``. The live ``~/.hermes`` is never read
for plugins nor written."""

from __future__ import annotations

import argparse
import contextlib
import io
import sys
from pathlib import Path
from typing import Any

import yaml
from sa_fakes import StockHooks
from sa_phase1 import FakeCli, Hermes

REPO = Path(__file__).resolve().parents[3]
CFG = {"backend": "subagents", "max_spawn_depth": 5}


def install(hermes: Path, settings: dict | None = None, delegation: dict | None = CFG) -> Path:
    plugins = hermes / "plugins"
    plugins.mkdir(exist_ok=True)
    link = plugins / "subagents"
    if not link.is_symlink():
        link.symlink_to(REPO / "subagents", target_is_directory=True)
    config: dict[str, Any] = {"model": {"default": "some-model"}, "plugins": {"enabled": ["subagents"]}}
    if settings:
        config["plugins"]["entries"] = {"subagents": {"settings": dict(settings)}}
    if delegation:
        config["delegation"] = dict(delegation)
    path = hermes / "config.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return path


class GlobalHooks(StockHooks):
    """StockHooks over the process's own plugin manager (no replacement manager)."""

    def __init__(self, manager: Any) -> None:
        self.manager = manager


class Host(Hermes):
    """Hermes started in the current HERMES_HOME: its plugins discovered and loaded by the stock manager."""

    def __init__(self, monkeypatch) -> None:
        import hermes_cli.plugins as host_plugins

        host_plugins.discover_plugins(force=True)
        self.monkeypatch = monkeypatch
        self.manager = host_plugins.get_plugin_manager()
        self.stock = GlobalHooks(self.manager)
        self.cli = FakeCli()  # the classic CLI process: its sessions' workspace is the cwd (stock plugin_session)
        self.manager._cli_ref = self.cli

    @property
    def plugin(self) -> Any:
        return self.manager._plugins.get("subagents")

    def command(self, name: str, text: str, session: str = "main") -> str:
        return str(self.manager._plugin_commands[name]["handler"](text, platform="cli", session_id=session))

    def cli_command(self, argv: list[str], answer: str = "") -> str:
        from hermes_cli.main import _attach_plugin_cli_command

        parser = argparse.ArgumentParser(prog="hermes")
        sub = parser.add_subparsers(dest="command")
        _attach_plugin_cli_command(sub, {"name": "subagents", **self.manager._cli_commands["subagents"]})
        out, old = io.StringIO(), sys.stdin
        sys.stdin = io.StringIO(answer)
        try:
            with contextlib.redirect_stdout(out):
                args = parser.parse_args(["subagents", *argv])
                args.func(args)
        finally:
            sys.stdin = old
        return out.getvalue()
