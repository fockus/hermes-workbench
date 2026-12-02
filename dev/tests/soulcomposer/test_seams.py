"""Seams of soul-composer (design.md § Contract) checked against the installed Hermes and the providers that
exist, plus the register(ctx) skeleton (Task 3). Run through scripts/hermes-pytest.sh; a missing seam fails."""

from __future__ import annotations

import argparse
import ast
import importlib.machinery
import inspect
import os
import sys
import types
from pathlib import Path

import pytest
import yaml
from sc_fakes import FakeContext

# The memory-bank plugin source (Wave 0, skill-memory-bank hermes/memory-bank); read before any fixture moves HOME.
MB_PLUGIN = Path(os.environ.get("SC_MEMORY_BANK_PLUGIN",
                                Path.home() / "Apps" / "skill-memory-bank" / "hermes" / "memory-bank"))


def test_plugin_context_registers_a_cli_command_with_setup_and_handler():
    from hermes_cli.plugins_context import PluginContext

    params = list(inspect.signature(PluginContext.register_cli_command).parameters)
    assert params[:5] == ["self", "name", "help", "setup_fn", "handler_fn"]


def test_on_session_start_is_a_hook_a_plugin_can_register():
    from hermes_cli.plugins import VALID_HOOKS
    from hermes_cli.plugins_context import PluginContext

    assert "on_session_start" in VALID_HOOKS
    assert list(inspect.signature(PluginContext.register_hook).parameters)[:3] == ["self", "hook_name", "callback"]


def test_profile_create_has_the_clone_flag():
    from hermes_cli.subcommands.profile import build_profile_parser

    parser = argparse.ArgumentParser()
    build_profile_parser(parser.add_subparsers(dest="command"), cmd_profile=lambda args: 0)
    args = parser.parse_args(["profile", "create", "tester", "--clone"])
    assert (args.profile_action, args.profile_name, args.clone) == ("create", "tester", True)


def test_profile_create_clone_copies_config_and_soul(sc_home):
    from hermes_cli.profiles import _CLONE_CONFIG_FILES, create_profile

    assert {"config.yaml", "SOUL.md"} <= set(_CLONE_CONFIG_FILES)
    (sc_home / "SOUL.md").write_text("<!-- soul-composer: build 0a -->\nmain soul\n", encoding="utf-8")
    made = create_profile("tester", clone_config=True, no_alias=True)
    assert made == sc_home / "profiles" / "tester"
    assert (made / "SOUL.md").read_text(encoding="utf-8") == "<!-- soul-composer: build 0a -->\nmain soul\n"
    assert yaml.safe_load((made / "config.yaml").read_text(encoding="utf-8"))["model"] == "fake"


def test_profile_yaml_keeps_description_and_description_auto(sc_home):
    from hermes_cli.profiles import read_profile_meta, write_profile_meta

    coder = sc_home / "profiles" / "coder"
    write_profile_meta(coder, description="coder", description_auto=False)
    assert yaml.safe_load((coder / "profile.yaml").read_text(encoding="utf-8")) == {
        "description": "coder", "description_auto": False}
    meta = read_profile_meta(coder)
    assert (meta["description"], meta["description_auto"]) == ("coder", False)


def test_bot_peers_is_a_top_level_mapping_of_config(sc_home):
    from hermes_cli.subcommands import peer

    peers = {"vps": {"url": "https://vps.example.invalid", "note": "remote"}}
    (sc_home / "config.yaml").write_text(yaml.safe_dump({"model": "fake", "bot_peers": peers}), encoding="utf-8")
    assert peer._load_peers() == peers


def test_hermes_imports_a_directory_plugin_under_hermes_plugins():
    from hermes_cli import plugins_loader

    assert plugins_loader._NS_PARENT == "hermes_plugins"
    assert '.replace("-", "_")' in inspect.getsource(plugins_loader.PluginLoaderMixin._directory_module_name)


def test_subagents_orchestrator_renders_its_soul_brick():
    from subagents import orchestrator

    assert list(inspect.signature(orchestrator.render_soul_brick).parameters) == []
    text = orchestrator.render_soul_brick()
    assert text.startswith("<!-- orchestrator:start -->") and text.endswith("<!-- orchestrator:end -->")


def test_memory_bank_plugin_exports_render_soul_brick_without_arguments():
    source = MB_PLUGIN / "__init__.py"
    assert source.is_file(), "memory-bank plugin not found at %s (set SC_MEMORY_BANK_PLUGIN)" % MB_PLUGIN
    tree = ast.parse(source.read_text(encoding="utf-8"))
    found = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "render_soul_brick"]
    assert len(found) == 1
    args = found[0].args
    assert not (args.posonlyargs or args.args or args.vararg or args.kwonlyargs or args.kwarg)


# ── the register(ctx) skeleton ──────────────────────────────────────────────


def _fake_cli(monkeypatch) -> types.ModuleType:
    cli = types.ModuleType("soulcomposer.cli")
    cli.__spec__ = importlib.machinery.ModuleSpec("soulcomposer.cli", None)
    cli.seen = []
    cli.setup = lambda parser: parser.add_argument("action")
    cli.handle = lambda args: cli.seen.append(args.action) or 7
    monkeypatch.setitem(sys.modules, "soulcomposer.cli", cli)
    return cli


def test_register_without_the_commands_module_registers_nothing(monkeypatch):
    import importlib.util

    import soulcomposer

    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None if name == "soulcomposer.cli" else real(name, *a))
    ctx = FakeContext()
    soulcomposer.register(ctx)
    assert (ctx.cli, ctx.hooks) == ({}, {})


def test_register_mounts_hermes_soul_with_lazily_imported_handlers(monkeypatch):
    import soulcomposer

    ctx = FakeContext()
    soulcomposer.register(ctx)
    cli = _fake_cli(monkeypatch)
    soulcomposer.register(ctx)
    soul = ctx.cli["soul"]
    parser = argparse.ArgumentParser(prog="hermes soul")
    soul.setup_fn(parser)
    assert soul.handler_fn(parser.parse_args(["build"])) == 7
    assert cli.seen == ["build"] and "build" in soul.help


def test_plugin_manifest_names_the_plugin():
    manifest = yaml.safe_load((Path(__file__).parents[2] / "soulcomposer" / "plugin.yaml").read_text(encoding="utf-8"))
    assert manifest["name"] == "soul-composer"


@pytest.fixture(autouse=True)
def _no_stale_product(monkeypatch):
    """A fresh soulcomposer import per test: the skeleton decides at register time."""
    for name in [m for m in sys.modules if m == "soulcomposer" or m.startswith("soulcomposer.")]:
        monkeypatch.delitem(sys.modules, name)
