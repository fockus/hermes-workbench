"""No test process can load the live ~/.hermes plugin set (track TI, wave 1 live).

The runner exports the real ~/.hermes as HERMES_HOME. A test that kept it discovered the live plugins on
the first hook Hermes fired (``classify_api_error`` -> ``invoke_hook``); with subagents enabled live its
``register`` opened the real ``kanban.db.init.lock``. ``tests/conftest.py`` now gives every test a private
HERMES_HOME and records any read of the live ``config.yaml`` or ``plugins/`` (checked on a temporary
protected root here, so this file never reads the real one).
"""
import importlib.util
import os
import sys

import pytest

GUARD = next(m for m in list(sys.modules.values())
             if os.path.realpath(getattr(m, "__file__", "") or "") == os.path.realpath(
                 os.path.join(os.path.dirname(__file__), "conftest.py")))


def test_a_test_starts_on_a_private_hermes_home_not_the_real_one():
    from hermes_constants import get_hermes_home

    home = os.path.realpath(str(get_hermes_home()))

    assert home != GUARD._REAL_HERMES and not home.startswith(GUARD._REAL_HERMES + os.sep)
    assert os.listdir(home) == [], "the private home starts empty: no config, no plugins"


def test_plugin_discovery_in_a_test_loads_no_plugin_from_the_live_set():
    import hermes_cli.plugins as host_plugins

    try:
        host_plugins.discover_plugins(force=True)
        manager = host_plugins.get_plugin_manager()
        loaded = {slug: getattr(p.module, "__file__", "") or "" for slug, p in manager._plugins.items()
                  if getattr(p, "module", None) is not None}
    finally:
        host_plugins._reset_plugin_managers_for_tests()

    live = os.path.join(GUARD._REAL_HERMES, "plugins") + os.sep
    assert not [s for s, f in loaded.items() if _from_live(f, live)], loaded


def _from_live(path, live):
    # a live plugin folder may be a link into this checkout: its resolved path alone lies outside the home
    return os.path.abspath(path).startswith(live) or os.path.realpath(path).startswith(live)


def test_a_plugin_linked_into_the_live_set_from_outside_counts_as_live(tmp_path):
    live, outside = tmp_path / "home" / "plugins", tmp_path / "checkout" / "linked"
    live.mkdir(parents=True)
    outside.mkdir(parents=True)
    (live / "linked").symlink_to(outside)

    assert _from_live(str(live / "linked" / "__init__.py"), str(live) + os.sep)
    assert not _from_live(str(outside / "__init__.py"), str(live) + os.sep)


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(os.path.dirname(__file__), path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("env", [
    lambda: _load(os.path.join("runtime", "rt_support.py"), "_ti_rt_support").clean_env(),
    lambda: _load(os.path.join("subagents", "test_packaging.py"), "_ti_test_packaging").RUNNER_ENV,
], ids=["runner-tests-clean-env", "packaging-runner-env"])
def test_an_env_for_a_runtime_subprocess_carries_the_runner_home_not_the_collection_one(env):
    assert env().get("HERMES_HOME") == GUARD._RUNNER_HERMES_HOME


@pytest.mark.parametrize("tmpdir, parent", [
    (lambda tmp: os.path.join(GUARD._REAL_HERMES, "cache", "scratch"), "/tmp"),
    (lambda tmp: str(tmp), None),
], ids=["tmpdir-under-real-home", "tmpdir-elsewhere"])
def test_the_collection_home_is_never_made_under_the_real_home(monkeypatch, tmp_path, tmpdir, parent):
    monkeypatch.setenv("TMPDIR", tmpdir(tmp_path))
    # gettempdir() probes its candidates with a write, which the guard refuses under the real home
    monkeypatch.setattr(GUARD.tempfile, "gettempdir", lambda: pytest.fail("the parent is chosen lexically"))

    assert GUARD._collection_parent() == parent


@pytest.mark.parametrize("record", ["live_reads", "_violations"])
def test_a_live_read_or_write_at_collection_fails_the_run_without_any_fixture(record):
    found = getattr(GUARD, record)
    found.append("open '/x/.hermes/config.yaml'")
    try:
        with pytest.raises(pytest.UsageError):
            GUARD.pytest_collection_finish(None)
    finally:
        found.pop()


def test_a_clean_collection_passes():
    assert not GUARD.live_reads and not GUARD._violations  # this run so far

    GUARD.pytest_collection_finish(None)



def test_no_read_of_the_live_set_happened_in_this_process_before_or_during_collection():
    # module-level code that runs while conftests and test modules import (``hermes_cli.config`` scans
    # the plugin manifests at import) must already see the private home
    assert GUARD.live_reads == [], GUARD.live_reads[:5]

@pytest.fixture
def protected(monkeypatch, tmp_path):
    """A temporary root the guard protects in place of the real home, with a config and a plugin."""
    root = tmp_path / "protected"
    (root / "plugins" / "live").mkdir(parents=True)
    (root / "plugins" / "live" / "plugin.yaml").write_text("name: live\n")
    (root / "config.yaml").write_text("plugins: {}\n")
    (root / "state.txt").write_text("other")
    monkeypatch.setattr(GUARD, "_REAL_HERMES", os.path.realpath(root))
    start = len(GUARD.live_reads)
    yield root
    del GUARD.live_reads[start:]  # expected here: keep this test's teardown check green


@pytest.mark.parametrize("read", [
    lambda r: (r / "config.yaml").read_text(),
    lambda r: (r / "plugins" / "live" / "plugin.yaml").read_bytes(),
    lambda r: os.listdir(r / "plugins"),
    lambda r: list(os.scandir(r / "plugins")),
], ids=["config", "manifest", "listdir", "scandir"])
def test_a_read_of_the_live_config_or_plugins_is_recorded(protected, read):
    start = len(GUARD.live_reads)

    read(protected)

    assert len(GUARD.live_reads) == start + 1, GUARD.live_reads[start:]


def test_a_read_through_a_plugin_folder_linked_out_of_the_home_is_live(monkeypatch, tmp_path):
    home, outside = tmp_path / "home", tmp_path / "checkout" / "linked"
    (home / "plugins").mkdir(parents=True)
    outside.mkdir(parents=True)
    (home / "plugins" / "linked").symlink_to(outside)
    monkeypatch.setattr(GUARD, "_REAL_HERMES", os.path.realpath(home))

    assert GUARD._live_set(os.path.join(GUARD._REAL_HERMES, "plugins", "linked", "plugin.yaml"))


def test_other_reads_under_the_home_are_not_recorded(protected):
    start = len(GUARD.live_reads)

    (protected / "state.txt").read_text()
    os.listdir(protected)

    assert GUARD.live_reads[start:] == []


@pytest.mark.parametrize("owned", ["workflows", "recall", "heartbeat", "soul"])
def test_a_child_process_write_in_a_wave2_plugin_folder_fails_the_session(protected, owned):
    # child-process writes escape the audit hook; the before/after snapshot of the owned folders catches them
    import subprocess

    before = GUARD._owned_snapshot()

    subprocess.run([sys.executable, "-c", "import os, sys; os.makedirs(sys.argv[1]); "
                    "open(os.path.join(sys.argv[1], 'state'), 'w').write('x')",
                    str(protected / owned / "sub")], check=True)

    assert set(GUARD._owned_snapshot()) - set(before) == {os.path.join(owned, "sub", "state")}
