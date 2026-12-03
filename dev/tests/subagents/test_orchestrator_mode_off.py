"""SA2-SOUL: the SOUL brick follows orchestrator_mode (AGR-039, contract:render_soul_brick-off) -- None while it
is off, per home and per module copy of the orchestrator, as Hermes loads one per home."""

import sys
import types

import pytest

COPY_PREFIXES = ("hermes_plugins.subagents", "hermes_plugins.subagents__home_b")


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "project"
    (folder / ".memory-bank").mkdir(parents=True)
    return folder


# The brick follows orchestrator_mode (AGR-039, contract:render_soul_brick-off): None while it is off.

def _built_brick():
    from pathlib import Path

    import subagents.orchestrator as module

    body = Path(module.__file__).with_name("soul_block.md").read_text(encoding="utf-8").strip()
    return "%s\n%s\n%s" % (module.BLOCK_START, body, module.BLOCK_END)


def _orchestrator(project, enabled):
    from subagents.orchestrator import Orchestrator

    return Orchestrator(cwd=lambda: str(project), enabled=enabled)


def test_brick_is_none_after_an_orchestrator_built_with_mode_off(hermes, isolated_home, project):
    from subagents.orchestrator import render_soul_brick

    _orchestrator(project, enabled=False)

    assert render_soul_brick() is None


@pytest.mark.parametrize("build", [False, True], ids=["no-orchestrator", "mode-on"])
def test_brick_with_mode_on_is_the_soul_block_between_markers_byte_for_byte(hermes, isolated_home, project, build):
    from subagents.orchestrator import render_soul_brick

    if build:
        _orchestrator(project, enabled=True)

    assert render_soul_brick() == _built_brick()


def test_brick_renders_again_once_mode_on_follows_mode_off(hermes, isolated_home, project):
    from subagents.orchestrator import render_soul_brick

    _orchestrator(project, enabled=False)
    _orchestrator(project, enabled=True)

    assert render_soul_brick() == _built_brick()


def test_mode_off_in_one_home_leaves_the_brick_of_another_home(hermes, isolated_home, project, monkeypatch):
    from subagents.orchestrator import render_soul_brick

    _orchestrator(project, enabled=False)
    other = isolated_home.parent / "other-home"
    other.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(other))

    assert render_soul_brick() == _built_brick()


@pytest.mark.parametrize("mode", [False, "off"])  # YAML reads a bare off as False
def test_register_with_mode_off_leaves_no_brick(hermes, isolated_home, monkeypatch, mode):
    import subagents
    from sa_fakes import FakeContext
    from subagents import launch, limiter
    from subagents.orchestrator import render_soul_brick

    monkeypatch.delitem(sys.modules, limiter.PROCESS_KEY, raising=False)
    monkeypatch.setattr(launch, "LEDGER", limiter.process_shared("ledger", launch.Ledger))

    subagents.register(FakeContext({"orchestrator_mode": mode}))

    assert render_soul_brick() is None


def _module_copy(monkeypatch, name):
    """A second copy of the orchestrator module under its own package name, as Hermes loads one per home."""
    import importlib.util
    from pathlib import Path

    import subagents.orchestrator as original

    if "hermes_plugins" not in sys.modules:  # Hermes' loader namespace
        monkeypatch.setitem(sys.modules, "hermes_plugins", types.ModuleType("hermes_plugins"))
    package = types.ModuleType(name)
    package.__path__ = [str(Path(original.__file__).parent)]
    monkeypatch.setitem(sys.modules, name, package)
    spec = importlib.util.spec_from_file_location(name + ".orchestrator", original.__file__)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    for sibling in ("soul", "limiter"):
        monkeypatch.delitem(sys.modules, "%s.%s" % (name, sibling), raising=False)
    spec.loader.exec_module(module)
    package.orchestrator = module
    return package


@pytest.fixture
def module_copy(monkeypatch):
    """``module_copy(name)`` -> ``_module_copy``; the modules its exec_module adds under COPY_PREFIXES go at teardown."""
    before = set(sys.modules)
    yield lambda name: _module_copy(monkeypatch, name)
    for key in [key for key in sys.modules if key.startswith(COPY_PREFIXES) and key not in before]:
        del sys.modules[key]


def test_mode_off_in_one_module_copy_reaches_the_brick_the_composer_takes_from_another(
        hermes, isolated_home, project, module_copy):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from soulcomposer.bricks import _provider_render

    home_a, home_b = isolated_home, isolated_home.parent / "home-b"
    home_b.mkdir()
    copy_a = module_copy("hermes_plugins.subagents")  # the bare name the composer takes first
    copy_b = module_copy("hermes_plugins.subagents__home_b")
    token = set_hermes_home_override(str(home_b))
    try:
        copy_b.orchestrator.Orchestrator(cwd=lambda: str(project), enabled=False)
        under_b = _provider_render("subagents")()
    finally:
        reset_hermes_home_override(token)
    token = set_hermes_home_override(str(home_a))
    try:
        under_a = _provider_render("subagents")()
    finally:
        reset_hermes_home_override(token)

    assert under_b is None
    assert under_a == copy_a.orchestrator.render_soul_brick() == _built_brick()


def test_mode_off_recorded_under_the_resolved_home_holds_for_a_symlinked_hermes_home(
        hermes, isolated_home, project, monkeypatch):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from subagents.orchestrator import render_soul_brick

    link = isolated_home.parent / "linked-home"
    link.symlink_to(isolated_home, target_is_directory=True)
    monkeypatch.setenv("HERMES_HOME", str(link))
    token = set_hermes_home_override(str(isolated_home.resolve()))  # the loader's scope during register(ctx)
    try:
        _orchestrator(project, enabled=False)
    finally:
        reset_hermes_home_override(token)

    assert render_soul_brick() is None
