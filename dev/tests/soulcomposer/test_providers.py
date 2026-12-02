"""Provider bricks and their cache (Task 5: REQ-005, REQ-015): fake provider plugins put into sys.modules the way
Hermes' loader names them (``hermes_plugins.<slug>``), built through ``build.build`` on the fixture store."""

from __future__ import annotations

import logging
import re
import sys
import types

import pytest
from sc_fakes import install_store

RULES = "<!-- mb-rules:start -->\n## Key rules\n- Rule %s.\n<!-- mb-rules:end -->"
# The providers' own skip test (memory-bank soul.py, subagents soul.py): the first physical line is the header.
PROVIDER_HEADER = re.compile(rb"(?:\xef\xbb\xbf)?[ \t]*<!-- soul-composer: build [0-9a-f]+ -->[ \t]*")


@pytest.fixture
def store(sc_home):
    return install_store(sc_home)


def _provider(monkeypatch, module_name, render, *, nested=False):
    mod = types.ModuleType(module_name)
    if nested:  # subagents today: render_soul_brick lives in <pkg>.orchestrator only
        mod.orchestrator = types.SimpleNamespace(render_soul_brick=render)
    else:
        mod.render_soul_brick = render
    monkeypatch.setitem(sys.modules, module_name, mod)
    return mod


def _build(sc_home, ctx=None):
    from soulcomposer.bricks import provider_resolver
    from soulcomposer.build import build

    return {r.bot: r for r in build(sc_home, provider_resolver(sc_home / "soul", ctx))}


def _soul(sc_home, bot="default"):
    return (sc_home if bot == "default" else sc_home / "profiles" / bot) / "SOUL.md"


def _cache(sc_home, name="memory-bank"):
    return sc_home / "soul" / ".cache" / ("%s.md" % name)


def _plant_cache(sc_home, text, name="memory-bank"):
    path = _cache(sc_home, name)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    st = path.stat()
    return path, (st.st_ino, st.st_mtime_ns, st.st_size, path.read_bytes())


def _stamp(path):
    st = path.stat()
    return st.st_ino, st.st_mtime_ns, st.st_size, path.read_bytes()


class _Ctx:
    def __init__(self, loaded):
        self.loaded = set(loaded)

    def has_plugin(self, name):
        return name in self.loaded


def test_a_working_provider_lands_in_the_build_and_in_a_private_cache(sc_home, store, monkeypatch):
    _provider(monkeypatch, "hermes_plugins.memory_bank", lambda: RULES % "one")

    results = _build(sc_home)

    assert results["default"].status == "written"
    assert "- Rule one." in _soul(sc_home).read_text(encoding="utf-8")
    cache = _cache(sc_home)
    assert cache.read_text(encoding="utf-8") == RULES % "one"
    assert cache.stat().st_mode & 0o777 == 0o600
    assert cache.parent.stat().st_mode & 0o777 == 0o700


def test_a_changed_render_reaches_soul_on_the_next_build(sc_home, store, monkeypatch):
    state = {"rule": "one"}
    _provider(monkeypatch, "hermes_plugins.memory_bank", lambda: RULES % state["rule"])
    _build(sc_home)
    state["rule"] = "two"

    results = _build(sc_home)

    assert results["default"].status == "written"
    soul = _soul(sc_home).read_text(encoding="utf-8")
    assert "- Rule two." in soul and "- Rule one." not in soul
    assert "- Rule two." in _cache(sc_home).read_text(encoding="utf-8")


def test_a_raising_provider_falls_back_to_its_cache_with_a_warning_naming_it(sc_home, store, monkeypatch, caplog):
    _provider(monkeypatch, "hermes_plugins.memory_bank", lambda: RULES % "cached")
    _build(sc_home)

    def broken():
        raise RuntimeError("mb-rules.sh failed")

    _provider(monkeypatch, "hermes_plugins.memory_bank", broken)
    (store / "bricks" / "identity.md").write_text("# Identity\nYou are a reworded assistant.\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        results = _build(sc_home)

    assert results["default"].status == "written"
    soul = _soul(sc_home).read_text(encoding="utf-8")
    assert "reworded assistant" in soul and "- Rule cached." in soul
    assert any("memory-bank" in rec.getMessage() and "cache" in rec.getMessage() for rec in caplog.records)


def test_a_raising_provider_without_a_cache_skips_only_that_bot(sc_home, store, monkeypatch):
    def broken():
        raise RuntimeError("mb-rules.sh failed")

    _provider(monkeypatch, "hermes_plugins.memory_bank", broken)

    results = _build(sc_home)

    assert results["default"].status == "skipped"
    assert not _soul(sc_home).exists()
    assert results["coder"].status == "written"  # coder's recipe has no provider brick
    assert not _cache(sc_home).exists()


@pytest.mark.parametrize("case", ["render-none", "render-empty", "not-loaded", "ctx-disabled"])
def test_a_disabled_provider_omits_its_brick_and_never_reads_the_cache(sc_home, store, monkeypatch, case):
    cache, before = _plant_cache(sc_home, RULES % "stale-cache")
    ctx = None
    if case == "render-none":
        _provider(monkeypatch, "hermes_plugins.memory_bank", lambda: None)
    elif case == "render-empty":
        _provider(monkeypatch, "hermes_plugins.memory_bank", lambda: "  \n")
    elif case == "not-loaded":
        monkeypatch.delitem(sys.modules, "hermes_plugins.memory_bank", raising=False)
    else:
        _provider(monkeypatch, "hermes_plugins.memory_bank", lambda: RULES % "live")
        ctx = _Ctx(loaded={"subagents"})
    with monkeypatch.context() as guard:
        _guard_reads(guard, cache)
        results = _build(sc_home, ctx)

    assert results["default"].status == "written"
    soul = _soul(sc_home).read_bytes().decode("utf-8")
    assert "mb-rules" not in soul and "# Identity" in soul
    assert _stamp(cache) == before


def _guard_reads(monkeypatch, cache):
    """Every way a file is opened fails the test when it opens the cache."""
    import builtins
    import io
    import os

    def guarded(real):
        def opener(file, *args, **kwargs):
            if isinstance(file, (str, os.PathLike)):
                assert os.fspath(file) != str(cache), "the cache of a disabled provider was read"
            return real(file, *args, **kwargs)
        return opener

    for owner, name in ((builtins, "open"), (io, "open"), (os, "open")):
        monkeypatch.setattr(owner, name, guarded(getattr(owner, name)))


def test_a_provider_loaded_under_a_second_hermes_home_is_found(sc_home, store, monkeypatch):
    monkeypatch.delitem(sys.modules, "hermes_plugins.memory_bank", raising=False)
    _provider(monkeypatch, "hermes_plugins.memory_bank__home_0123456789ab", lambda: RULES % "second-home")

    _build(sc_home)

    assert "- Rule second-home." in _soul(sc_home).read_text(encoding="utf-8")


def test_subagents_render_is_taken_from_its_orchestrator_module(sc_home, store, monkeypatch):
    block = "<!-- orchestrator:start -->\n## Orchestrator\n- Delegate.\n<!-- orchestrator:end -->"
    _provider(monkeypatch, "hermes_plugins.memory_bank", lambda: RULES % "one")
    _provider(monkeypatch, "hermes_plugins.subagents", lambda: block, nested=True)
    recipe = store / "recipes" / "coder.yaml"
    recipe.write_text("bricks: [identity, coder, provider:subagents]\n", encoding="utf-8")

    _build(sc_home)

    assert "- Delegate." in _soul(sc_home, "coder").read_text(encoding="utf-8")
    assert _cache(sc_home, "subagents").read_text(encoding="utf-8") == block


def test_a_provider_sync_sees_the_composer_header_and_writes_nothing(sc_home, store, monkeypatch):
    _provider(monkeypatch, "hermes_plugins.memory_bank", lambda: RULES % "one")
    _build(sc_home)
    soul = _soul(sc_home)
    before = _stamp(soul)

    def provider_sync(path):
        """The providers' startup sync, reduced to its skip decision: composed files belong to the composer."""
        data = path.read_bytes()
        if PROVIDER_HEADER.fullmatch(data.split(b"\n", 1)[0].rstrip(b"\r")):
            return False
        path.write_bytes(data + b"\n<!-- mb-rules:start -->\nduplicate\n<!-- mb-rules:end -->\n")
        return True

    assert provider_sync(soul) is False
    assert _stamp(soul) == before


def test_a_raising_provider_without_a_cache_renders_once_for_every_recipe(sc_home, store, monkeypatch):
    from soulcomposer.bricks import MissingBrick, provider_resolver

    calls = []

    def broken():
        calls.append(1)
        raise RuntimeError("mb-rules.sh failed")

    _provider(monkeypatch, "hermes_plugins.memory_bank", broken)
    resolve = provider_resolver(sc_home / "soul")

    for bot in ("default", "coder", "tester"):
        with pytest.raises(MissingBrick):
            resolve("provider:memory-bank", bot)

    assert len(calls) == 1
