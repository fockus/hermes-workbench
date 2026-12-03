"""The compaction spill module code-mode uses is the calling profile's (Astra review round 1).

Two Hermes profiles in one process each load their own codemode and compaction copies
(``hermes_plugins.<slug>`` and ``hermes_plugins.<slug>__home_<digest>``), each spill module with its
own suppression ContextVar. The plugin managers are stand-ins holding the loaded-plugin records the
stock loader keeps; the modules are real module objects in sys.modules.
"""

import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace

SPILL_LINK = Path(__file__).resolve().parents[2] / "codemode" / "spill_link.py"


def _module(monkeypatch, name: str) -> types.ModuleType:
    module = types.ModuleType(name)
    monkeypatch.setitem(sys.modules, name, module)
    return module


def _manager(**plugins: str) -> SimpleNamespace:
    return SimpleNamespace(_plugins={key: SimpleNamespace(module=sys.modules[pkg], enabled=True,
                                                          manifest=SimpleNamespace(name=key))
                                     for key, pkg in plugins.items()})


def test_the_spill_module_is_the_calling_profiles_even_when_another_profile_loaded_first(hermes, monkeypatch):
    from hermes_cli import plugins

    for name in ("hermes_plugins.codemode", "hermes_plugins.compaction", "hermes_plugins.compaction.spill",
                 "hermes_plugins.codemode__home_b", "hermes_plugins.compaction__home_b",
                 "hermes_plugins.compaction__home_b.spill"):
        _module(monkeypatch, name)
    spec = importlib.util.spec_from_file_location("hermes_plugins.codemode__home_b.spill_link", SPILL_LINK)
    link = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, link)
    spec.loader.exec_module(link)
    profile_a = _manager(codemode="hermes_plugins.codemode", compaction="hermes_plugins.compaction")
    profile_b = _manager(codemode="hermes_plugins.codemode__home_b", compaction="hermes_plugins.compaction__home_b")
    monkeypatch.setattr(plugins, "get_plugin_manager", lambda: profile_a)  # the other profile is "active"
    monkeypatch.setattr(plugins, "_plugin_managers_by_home", {"a": profile_a, "b": profile_b})
    alone = _manager(codemode="hermes_plugins.codemode__home_b")

    found = link.compaction_spill()
    monkeypatch.setattr(plugins, "_plugin_managers_by_home", {"a": profile_a, "b": alone})
    without = link.compaction_spill()

    assert found is sys.modules["hermes_plugins.compaction__home_b.spill"]
    assert without is None  # that profile has no compaction: no spill, never another profile's
