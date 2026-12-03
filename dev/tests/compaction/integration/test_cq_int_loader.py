"""The compaction and keep-going plugins load the way the live Hermes loader imports them.

``hermes_cli/plugins_loader.py`` imports a directory plugin as ``hermes_plugins.<slug>`` with only the
plugin folder searchable; the repo root is not on ``sys.path`` in a live Hermes. The probe runs in a
subprocess of the same interpreter and dependency path with the repo root (and cwd) removed,
then calls ``register(ctx)`` on a recording context. Nothing is installed into the live Hermes.
"""
import json
import subprocess
import sys
from pathlib import Path

import agent

REPO = Path(__file__).resolve().parents[3]
CHECKOUT = str(Path(agent.__file__).resolve().parents[1])

PROBE = """
import importlib.util, json, sys, types
plugin_dir, slug, repo, checkout = sys.argv[1:5]
sys.path[:] = [p for p in sys.path if p not in ("", ".", repo)] + [checkout]  # checkout: as the runtime
parent = types.ModuleType("hermes_plugins")
parent.__path__ = []
sys.modules["hermes_plugins"] = parent
name = "hermes_plugins." + slug
spec = importlib.util.spec_from_file_location(name, plugin_dir + "/__init__.py", submodule_search_locations=[plugin_dir])
module = importlib.util.module_from_spec(spec)
sys.modules[name] = module
spec.loader.exec_module(module)

class Ctx:
    hooks, engines = [], []
    def register_hook(self, hook, callback, **kwargs):
        self.hooks.append(hook)
    def register_context_engine(self, engine):
        self.engines.append(engine.name)
    def get_config(self, key, default=None):
        return {"enabled": True} if key == "watchdog" else default
    def __getattr__(self, attr):
        return lambda *args, **kwargs: None

ctx = Ctx()
module.register(ctx)
print(json.dumps({"hooks": sorted(set(ctx.hooks)), "engines": ctx.engines,
                  "repo_packages": sorted(m for m in sys.modules if m.split(".")[0] in ("compaction", "keep_going"))}))
"""


def load_like_hermes(plugin_dir: Path, slug: str) -> dict:
    out = subprocess.run([sys.executable, "-c", PROBE, str(plugin_dir), slug, str(REPO), CHECKOUT],
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-3000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_compaction_plugin_registers_the_spill_hook_and_the_quality_engine_as_hermes_loads_it():
    loaded = load_like_hermes(REPO / "compaction" / "plugin", "compaction")

    assert loaded == {"hooks": ["transform_tool_result"], "engines": ["quality"], "repo_packages": []}


def test_keep_going_plugin_registers_its_hooks_and_the_watchdog_as_hermes_loads_it():
    loaded = load_like_hermes(REPO / "keep-going", "keep_going")

    assert {"pre_llm_call", "post_tool_call", "pre_verify", "post_llm_call", "pre_tool_call",
            "pre_api_request"} <= set(loaded["hooks"])
    assert loaded["repo_packages"] == []
