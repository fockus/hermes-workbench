"""Which home's provider module renders a ``provider:<name>`` brick (I-039, decision (e)): the plugin context's own
manager decides when the context has one; a context without a manager keeps the ``sys.modules`` lookup."""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace

from sc_fakes import install_store

BARE = "hermes_plugins.memory_bank"
HOME_B = "hermes_plugins.memory_bank__home_0123456789ab"


def _module(monkeypatch, name: str, text: str) -> types.ModuleType:
    mod = types.ModuleType(name)
    mod.render_soul_brick = lambda: text
    monkeypatch.setitem(sys.modules, name, mod)
    return mod


class _Manager:
    def __init__(self, plugins: dict):
        self._plugins = plugins


class _ManagedContext:
    """The PluginContext subset the resolver reads: ``_manager._plugins`` (plugins_context.py:58-65)."""

    def __init__(self, module, *, enabled=True, key="memory-bank"):
        entry = SimpleNamespace(manifest=SimpleNamespace(name="memory-bank"), module=module, enabled=enabled)
        self._manager = _Manager({key: entry})
        self.asked: list[str] = []

    def has_plugin(self, plugin_id: str) -> bool:  # as the real one; the resolver must not need it
        self.asked.append(plugin_id)
        return any(p.enabled and (k == plugin_id or p.manifest.name == plugin_id)
                   for k, p in self._manager._plugins.items())


class _BareContext:
    """Like sc_fakes.FakeContext / the contract RecordingContext: no manager, only has_plugin."""

    def has_plugin(self, plugin_id: str) -> bool:
        return plugin_id == "memory-bank"


def _resolve(sc_home, ctx):
    from soulcomposer.bricks import provider_resolver

    return provider_resolver(sc_home / "soul", ctx)("provider:memory-bank", "default")


def test_a_context_manager_picks_its_home_module_over_the_bare_one(sc_home, monkeypatch):
    install_store(sc_home)
    _module(monkeypatch, BARE, "rules of home A")
    ctx = _ManagedContext(_module(monkeypatch, HOME_B, "rules of home B"))
    assert _resolve(sc_home, ctx) == "rules of home B"
    assert ctx.asked == []


def test_a_provider_the_manager_lists_disabled_is_left_out_without_cache(sc_home, monkeypatch):
    store = install_store(sc_home)
    cache = store / ".cache"
    cache.mkdir(mode=0o700)
    (cache / "memory-bank.md").write_text("cached rules", encoding="utf-8")
    (cache / "memory-bank.md").chmod(0o600)
    before = (cache / "memory-bank.md").read_bytes()
    mod = _module(monkeypatch, BARE, "rules of home A")
    ctx = _ManagedContext(mod, enabled=False)
    assert _resolve(sc_home, ctx) is None
    assert ctx.asked == []
    assert (cache / "memory-bank.md").read_bytes() == before


def test_a_context_without_a_manager_keeps_the_sys_modules_lookup(sc_home, monkeypatch):
    install_store(sc_home)
    _module(monkeypatch, BARE, "rules of home A")
    assert _resolve(sc_home, _BareContext()) == "rules of home A"


def test_the_real_plugin_context_exposes_manager_plugins_with_module():
    from hermes_cli.plugins import LoadedPlugin, PluginManager
    from hermes_cli.plugins_context import PluginContext
    from hermes_cli.plugins_manifest import PluginManifest

    manifest = PluginManifest(name="memory-bank")
    ctx = PluginContext(manifest, PluginManager())
    assert isinstance(ctx._manager._plugins, dict)
    module = types.ModuleType(HOME_B)
    ctx._manager._plugins["memory-bank"] = LoadedPlugin(manifest=manifest, module=module, enabled=True)
    entry = ctx._manager._plugins["memory-bank"]
    assert (entry.module, entry.enabled, entry.manifest.name) == (module, True, "memory-bank")
    assert ctx.has_plugin("memory-bank")
