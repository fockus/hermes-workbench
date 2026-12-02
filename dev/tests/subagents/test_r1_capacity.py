"""Astra review round 1, part 3 (track A), limiter.py:123: Hermes loads the plugin once per Hermes home in one
process (``hermes_plugins.subagents`` and ``hermes_plugins.subagents__home_<digest>``,
hermes_cli/plugins_loader.py:795-803). Capacity (8 running, 4 per provider) is counted once for the process; a
queued launch is still started by the plugin load (profile) that queued it."""

import importlib
import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN = Path(__file__).resolve().parents[2] / "subagents"
GOAL = "Summarize the changelog of the last release for the team"


def _load(monkeypatch, name):
    spec = importlib.util.spec_from_file_location(name, PLUGIN / "__init__.py",
                                                  submodule_search_locations=[str(PLUGIN)])
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return SimpleNamespace(**{part: importlib.import_module("%s.%s" % (name, part))
                              for part in ("limiter", "launch", "callers", "calls")})


@pytest.fixture
def homes(monkeypatch, hermes):
    """Two plugin namespaces of one process, as the loader names them; every earlier load of the plugin is gone."""
    for name in [m for m in sys.modules if m == "subagents" or m.startswith("subagents.")]:
        monkeypatch.delitem(sys.modules, name)
    ns = types.ModuleType("hermes_plugins")
    ns.__path__ = []
    monkeypatch.setitem(sys.modules, "hermes_plugins", sys.modules.get("hermes_plugins", ns))
    names = ("hermes_plugins.subagents", "hermes_plugins.subagents__home_0123456789ab")
    yield [_load(monkeypatch, name) for name in names]
    for name in [m for m in sys.modules if m.startswith(names) or m == "subagents" or m.startswith("subagents.")]:
        sys.modules.pop(name, None)


def test_two_plugin_namespaces_share_the_eight_running_and_four_per_provider_caps(homes):
    a, b = (home.limiter.get_limiter() for home in homes)

    assert [a.acquire("a-%d" % n, provider="anthropic") for n in range(4)] == ["running"] * 4
    assert b.acquire("b-anthropic", provider="anthropic") == "queued"
    assert [b.acquire("b-%d" % n, provider="openai") for n in range(4)] == ["running"] * 4
    assert a.acquire("a-gemini", provider="gemini") == "queued"


def test_a_slot_freed_under_one_namespace_tells_the_requester_another_namespace_queued(homes):
    from agent.subagent_lifecycle import bind_subagent_parent

    a, b = homes
    for n in range(4):
        a.limiter.get_limiter().acquire("busy-%d" % n, provider="anthropic")
    calls = a.calls.Calls()
    owner = a.launch.Launcher(a.limiter.get_limiter(), a.callers.CallerMap(), calls)
    started = []
    owner._promoted = lambda item: started.append(item.launch_id)  # the queuing load tells its requester
    calls.stage(a.calls.Call("main-a", "t1", "call-1", [a.calls.Slot(0, {"goal": GOAL},
                                                                      a.callers.Spawn(None, None, None))]))
    parent = SimpleNamespace(session_id="main-a", _current_turn_id="t1", provider="anthropic")
    with bind_subagent_parent(parent), pytest.raises(Exception, match="Queued as"):
        owner.admit({"goal": GOAL, "index": 0}, {"provider": "anthropic"})
    other = b.launch.Launcher(b.limiter.get_limiter(), b.callers.CallerMap(), b.calls.Calls())
    b.launch.LEDGER.held["child-busy-0"] = "busy-0"  # a child of the other home holds one anthropic slot

    other.subagent_stop(child_session_id="child-busy-0")

    assert len(started) == 1 and started[0].startswith("launch-")
