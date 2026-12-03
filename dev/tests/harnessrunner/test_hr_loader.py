"""The plugin loads like the live Hermes loader loads it (wave-1 protocol, plugin packaging): as
`hermes_plugins.harness_runner` with only its own folder searchable and the repo root off sys.path, so
every import between its modules must be relative."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "harnessrunner"
LOADER = r"""
import importlib, importlib.util, pathlib, sys, types
root, plugin = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
sys.path[:] = [p for p in sys.path if p and pathlib.Path(p).resolve() != root]
assert importlib.util.find_spec("harnessrunner") is None, "the repo root is still importable"
namespace = types.ModuleType("hermes_plugins")
namespace.__path__ = []
sys.modules["hermes_plugins"] = namespace
name = "hermes_plugins.harness_runner"
spec = importlib.util.spec_from_file_location(name, plugin / "__init__.py", submodule_search_locations=[str(plugin)])
module = importlib.util.module_from_spec(spec)
sys.modules[name] = module
spec.loader.exec_module(module)


class Context:
    def __getattr__(self, attr):
        return lambda *args, **kwargs: None


module.register(Context())
for path in sorted(plugin.rglob("*.py")):
    parts = path.relative_to(plugin).with_suffix("").parts
    if parts[-1] != "__init__":
        importlib.import_module(".".join((name, *parts)))
adapters = sys.modules[name + ".adapters"]
print("LOADED", adapters.get_adapter("claude-code").harness, adapters.get_adapter("codex").harness,
      sys.modules[name + ".api"].Runner.__module__)
"""


def test_hr_loader_plugin_loads_like_the_live_hermes_loader(tmp_path, fake_bin):
    # fake_bin: register(ctx) checks the harness CLIs, so the subprocess must find fakes, never the real ones
    proc = subprocess.run([sys.executable, "-c", LOADER, str(ROOT), str(PLUGIN)], cwd=tmp_path,
                          capture_output=True, text=True, timeout=120)

    assert proc.returncode == 0, proc.stderr[-3000:]
    assert proc.stdout.split() == ["LOADED", "claude-code", "codex", "hermes_plugins.harness_runner.runner"]
