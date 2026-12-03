"""A cold load through a host loader (REQ-026; Hermes' plugin loader contract): import plus register publish
the five harness tools and the `harness` CLI well inside Hermes' 10 s deadline without waiting for the slow
CLI probes they start; a seam that fails late propagates, so the host's rollback leaves nothing registered."""

import json
import sys
from pathlib import Path

import harnessrunner

TOOL_NAMES = ["harness_list", "harness_read", "harness_send", "harness_stop", "harness_resume"]


COLD_LOAD = r"""
import importlib.util, json, pathlib, sys, time, types
root, plugin, fail, log = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), sys.argv[3] == "fail", sys.argv[4]
sys.path[:] = [p for p in sys.path if p and pathlib.Path(p).resolve() != root]
namespace = types.ModuleType("hermes_plugins")
namespace.__path__ = []
sys.modules["hermes_plugins"] = namespace


class Context:
    # Hermes' PluginContext seams, recording into the host registry; a late seam can fail like a name clash
    def __init__(self, registry):
        self.registry = registry

    def register_tool(self, name, toolset, schema, handler, check_fn=None, requires_env=None, is_async=False,
                      description="", emoji="", override=False):
        self.registry.append(("tool", name))

    def register_cli_command(self, name, help, setup_fn, handler_fn=None, description=""):
        if fail:
            raise RuntimeError("cli command %s clashes" % name)
        self.registry.append(("cli", name))


registry, error = [], None
started = time.monotonic()
try:  # the host loader: import, register; on an exception it disposes what the plugin registered
    spec = importlib.util.spec_from_file_location("hermes_plugins.harness_runner", plugin / "__init__.py",
                                                  submodule_search_locations=[str(plugin)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    module.register(Context(registry))
except Exception as exc:
    error = "%s: %s" % (type(exc).__name__, exc)
    registry.clear()
took = time.monotonic() - started
deadline = time.monotonic() + 10
while time.monotonic() < deadline and "--help" not in pathlib.Path(log).read_text(errors="replace"):
    time.sleep(0.05)  # the probes did start (they answer only after 12 s)
probes = "--help" in pathlib.Path(log).read_text(errors="replace")
print(json.dumps({"took": took, "registry": registry, "error": error, "probes": probes}))
"""


def cold_load(tmp_path, fake_bin, mode: str) -> dict:
    import subprocess

    fake_bin.install("claude", help_sleep=12)
    fake_bin.install("codex", help_sleep=12)
    log = fake_bin.dir / "claude.log.jsonl"
    log.touch()
    root = Path(harnessrunner.__file__).resolve().parents[1]
    proc = subprocess.run([sys.executable, "-c", COLD_LOAD, str(root), str(root / "harnessrunner"), mode, str(log)],
                          cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr[-3000:]
    return json.loads(proc.stdout.splitlines()[-1])


def test_a_cold_load_publishes_five_tools_and_the_cli_within_the_deadline_without_waiting_for_probes(tmp_path,
                                                                                                      fake_bin):
    loaded = cold_load(tmp_path, fake_bin, "ok")

    assert loaded["error"] is None and loaded["probes"], loaded
    assert loaded["registry"] == [["tool", name] for name in TOOL_NAMES] + [["cli", "harness"]]
    assert loaded["took"] < 10, loaded  # Hermes' import + register deadline; the probes take 12 s


def test_a_late_registration_failure_leaves_nothing_registered_in_the_host(tmp_path, fake_bin):
    loaded = cold_load(tmp_path, fake_bin, "fail")

    assert loaded["error"] == "RuntimeError: cli command harness clashes" and loaded["registry"] == []
