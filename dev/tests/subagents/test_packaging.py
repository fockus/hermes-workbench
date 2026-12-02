"""Plugin packaging: a live Hermes imports the plugin folder as ``hermes_plugins.subagents`` with only
that folder as its search location, and the repo root is not on sys.path
(hermes_cli/plugins_loader.py `_load_directory_module`). Loaded that way, register(ctx) must wire the
plugin, not fall back to the degrade warning (protocol.md § Plugin packaging)."""

import json
import os
import re
import subprocess
import textwrap
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PLUGIN = REPO / "subagents"
HERMES_PYTHON_SH = REPO / "scripts" / "hermes-python.sh"
RUNNER_ENV = dict(os.environ)  # read at collection, before the autouse fixture moves HOME (SPIKE.md § 9)
# tests/conftest.py moved HERMES_HOME to a temp home at import and kept the runner's value aside
if RUNNER_ENV.get("_HERMES_TESTS_RUNNER_HOME"):
    RUNNER_ENV["HERMES_HOME"] = RUNNER_ENV["_HERMES_TESTS_RUNNER_HOME"]
elif RUNNER_ENV.get("_HERMES_TESTS_RUNNER_HOME") == "":
    RUNNER_ENV.pop("HERMES_HOME", None)

DRIVER = textwrap.dedent('''
    import importlib.util, json, logging, os, sys, types

    args = json.loads(sys.argv[1])
    os.environ["HOME"], os.environ["HERMES_HOME"] = args["home"], args["hermes_home"]
    repo = os.path.realpath(args["repo"])
    sys.path[:] = [p for p in sys.path if os.path.realpath(p or os.getcwd()) != repo]
    sys.path.append(args["fakes"])

    warnings = []

    class Collect(logging.Handler):
        def emit(self, record):
            if record.levelno >= logging.WARNING and record.name.startswith("subagents"):
                warnings.append(record.getMessage())

    logging.getLogger().addHandler(Collect())
    out = {"warnings": warnings}
    try:
        try:
            import subagents  # noqa: F401
            out["repo_package_importable"] = True
        except ImportError:
            out["repo_package_importable"] = False
        from sa_fakes import FakeContext

        if "hermes_plugins" not in sys.modules:
            ns = types.ModuleType("hermes_plugins")
            ns.__path__ = []
            sys.modules["hermes_plugins"] = ns
        name, plugin = "hermes_plugins.subagents", args["plugin"]
        spec = importlib.util.spec_from_file_location(name, os.path.join(plugin, "__init__.py"),
                                                      submodule_search_locations=[plugin])
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        ctx = FakeContext()
        module.register(ctx)
        out.update(providers=len(ctx.providers), hooks=sorted(ctx.hooks), tools=sorted(ctx.tools),
                   commands=sorted(ctx.commands), cli=sorted(ctx.cli),
                   absolute_subagents_loaded="subagents" in sys.modules)
    except BaseException as exc:
        out["error"] = "%s: %s" % (type(exc).__name__, exc)
    print("SA_LOADER_JSON=" + json.dumps(out))
''')


def _load_like_hermes(tmp_path: Path) -> dict:
    driver = tmp_path / "loader_driver.py"
    driver.write_text(DRIVER)
    home = tmp_path / "loader-home"
    (home / ".hermes").mkdir(parents=True)
    work = tmp_path / "loader-cwd"
    work.mkdir()
    payload = json.dumps({"home": str(home), "hermes_home": str(home / ".hermes"), "repo": str(REPO),
                          "plugin": str(PLUGIN), "fakes": str(Path(__file__).parent)})
    proc = subprocess.run(["bash", str(HERMES_PYTHON_SH), str(driver), payload], cwd=work, env=RUNNER_ENV,
                          capture_output=True, text=True, timeout=300)
    found = re.search(r"^SA_LOADER_JSON=(.*)$", proc.stdout, re.M)
    assert found, "loader driver printed no result (rc=%d): %s" % (proc.returncode, proc.stderr[-1500:])
    return json.loads(found.group(1))


def test_register_loaded_as_hermes_plugins_subagents_without_repo_root_wires_plugin(tmp_path):
    seen = _load_like_hermes(tmp_path)

    assert seen["repo_package_importable"] is False, "the repo root was still on sys.path"
    assert "error" not in seen, seen.get("error")
    assert seen["warnings"] == []
    assert seen["providers"] == 1
    assert "send_message" in seen["tools"]
    assert {"agents", "subagents"} <= set(seen["commands"])
    assert seen["cli"] == ["subagents"]
    assert seen["absolute_subagents_loaded"] is False
