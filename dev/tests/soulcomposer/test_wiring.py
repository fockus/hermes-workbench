"""soul-composer's register(ctx) (Task 10, REQ-010): ``hermes soul`` mounted with the plugin context in its parser
defaults, the session-start build of the main profile, and the degradation when a Hermes seam is missing.

The context is sc_fakes.FakeContext; the store is the fixture store under the temporary ``sc_home``."""

from __future__ import annotations

import argparse
import logging
import socket
import sys
import types

import pytest
import yaml
from sc_fakes import FakeContext, install_store

MB_TEXT = "MEMORY BANK RULES FROM A FAKE PROVIDER"


class _NoMemoryBank(FakeContext):
    """A plugin context of a home where memory-bank is not enabled."""

    def has_plugin(self, plugin_id: str) -> bool:
        return plugin_id != "memory-bank"


@pytest.fixture
def store(sc_home, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "MAC.local")
    return install_store(sc_home)


@pytest.fixture
def plugin():
    import soulcomposer

    return soulcomposer


def _registered(plugin, ctx=None):
    ctx = ctx or FakeContext()
    plugin.register(ctx)
    return ctx


def _soul(sc_home, bot="default"):
    return (sc_home if bot == "default" else sc_home / "profiles" / bot) / "SOUL.md"


def _snapshot(root):
    return {str(p.relative_to(root)): (p.read_bytes() if p.is_file() else None, p.stat().st_mtime_ns)
            for p in sorted(root.rglob("*"))}


def _start(ctx):
    for callback in ctx.hooks["on_session_start"]:
        assert callback(session_id="s1", model="fake", platform="cli") is None


def _run(ctx, capsys, *argv):
    soul = ctx.cli["soul"]
    parser = argparse.ArgumentParser(prog="hermes soul")
    soul.setup_fn(parser)
    rc = soul.handler_fn(parser.parse_args(list(argv)))
    out = capsys.readouterr()
    return rc, out.out + out.err


def _team(store, members):
    (store / "team.yaml").write_text(yaml.safe_dump({"members": members}, sort_keys=False), encoding="utf-8")


def test_register_mounts_soul_and_one_session_start_hook(plugin):
    ctx = _registered(plugin)
    assert "soul" in ctx.cli and len(ctx.hooks["on_session_start"]) == 1


def test_a_session_start_in_the_main_profile_builds_every_local_member(plugin, store, sc_home):
    members = yaml.safe_load((store / "team.yaml").read_text(encoding="utf-8"))["members"]
    _team(store, members + [{"profile": "scout", "role": "scout", "zone": "remote", "reports_to": "default",
                             "host": "vps", "bricks": ["identity"]}])
    _start(_registered(plugin))
    for bot in ("default", "coder"):
        assert _soul(sc_home, bot).read_text(encoding="utf-8").startswith("<!-- soul-composer: build ")
    assert not (sc_home / "profiles" / "scout").exists()


def test_a_session_start_in_another_profile_writes_nothing(plugin, store, sc_home, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(sc_home / "profiles" / "coder"))
    before = _snapshot(sc_home)
    _start(_registered(plugin))
    assert _snapshot(sc_home) == before


def test_a_second_session_start_without_changes_writes_nothing(plugin, store, sc_home):
    ctx = _registered(plugin)
    _start(ctx)
    before = _snapshot(sc_home)
    _start(ctx)
    assert _snapshot(sc_home) == before


def test_a_session_start_without_a_store_is_silent(plugin, sc_home, caplog):
    before = _snapshot(sc_home)
    with caplog.at_level(logging.WARNING):
        _start(_registered(plugin))
    assert _snapshot(sc_home) == before and caplog.records == []


def test_a_session_start_with_a_cyclic_team_warns_and_never_raises(plugin, store, sc_home, caplog):
    members = yaml.safe_load((store / "team.yaml").read_text(encoding="utf-8"))["members"]
    members[0]["reports_to"] = "coder"
    _team(store, members)
    with caplog.at_level(logging.WARNING, logger="soulcomposer"):
        _start(_registered(plugin))
    assert [r for r in caplog.records if "cycle" in r.getMessage()] == caplog.records and len(caplog.records) == 1
    assert not _soul(sc_home).exists() and not _soul(sc_home, "coder").exists()


def test_a_seam_mismatch_mounts_commands_that_refuse_and_write_nothing(plugin, store, sc_home, monkeypatch,
                                                                     capsys, caplog):
    import hermes_cli.profiles

    monkeypatch.delattr(hermes_cli.profiles, "get_active_profile_name")
    before = _snapshot(sc_home)
    with caplog.at_level(logging.WARNING, logger="soulcomposer"):
        ctx = _registered(plugin)
    assert ctx.hooks == {} and len(caplog.records) == 1
    assert "get_active_profile_name" in caplog.records[0].getMessage()
    rc, out = _run(ctx, capsys, "build")
    assert rc == 1
    assert out.strip() == ("soul-composer: Hermes seams missing (hermes_cli.profiles.get_active_profile_name); "
                           "nothing written")
    assert _snapshot(sc_home) == before


@pytest.fixture
def memory_bank(monkeypatch):
    mod = types.ModuleType("hermes_plugins.memory_bank")
    mod.render_soul_brick = lambda: MB_TEXT
    monkeypatch.setitem(sys.modules, "hermes_plugins.memory_bank", mod)
    return mod


def test_the_cli_build_uses_the_plugin_context(plugin, store, sc_home, memory_bank, capsys):
    ctx = _registered(plugin, _NoMemoryBank())
    rc, out = _run(ctx, capsys, "build")
    assert rc == 0, out
    assert MB_TEXT not in _soul(sc_home).read_text(encoding="utf-8")


def test_absorb_renders_providers_through_the_plugin_context(plugin, store, sc_home, memory_bank, capsys):
    ctx = _registered(plugin, _NoMemoryBank())
    assert _run(ctx, capsys, "build")[0] == 0
    rc, out = _run(ctx, capsys, "absorb", "default")
    assert rc == 0 and MB_TEXT not in out, out
