"""The REQ-023/036 driver runs the Hermes bootstrap: it must see the runner's HOME and HERMES_HOME, never
the temporary ones bench() sets (a borrowed temp home gets a dependency sync of its own, SPIKE.md § 9)."""
import os

import cm_probe_patch


def test_the_driver_env_carries_the_runner_homes_not_the_bench_ones(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))

    env = cm_probe_patch._driver_env()

    for name in ("HOME", "HERMES_HOME"):
        if name in env:
            assert not os.path.realpath(env[name]).startswith(os.path.realpath(tmp_path)), (name, env[name])
    assert env["HOME"] == cm_probe_patch._RUNNER_HOME
    assert env.get("HERMES_HOME") == (os.environ["_HERMES_TESTS_RUNNER_HOME"] or None)
