"""Cross-plugin (REQ-036, subagents REQ-014): hermes-subagents' real typed-child filter, attached through its
real ``CodeModeLink`` to ``codemode.register_tool_filter``, hides a forbidden tool from that child's list and
tool_search on a patched temporary copy of Hermes; the main session keeps it. No mocks: the patched copy runs
in a fresh Hermes interpreter (``scripts/hermes-python.sh``); the installed Hermes is only read."""

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from cm_phase2_world import stock_file

REPO = Path(__file__).resolve().parents[3]
PATCH = REPO / "codemode" / "patch" / "tool-list-hook.patch"
_RUNNER_HOME = os.environ.get("HOME", "")  # read at import, before isolated_home moves HOME

DRIVER = r'''
import importlib.abc, importlib.util, json, os, sys
from pathlib import Path
args = json.loads(sys.argv[1])
os.environ["HERMES_HOME"] = args["home"]


class Patched(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        found = args["modules"].get(name)
        return importlib.util.spec_from_file_location(name, found) if found else None


sys.meta_path.insert(0, Patched())
import model_tools
import codemode
from subagents.callers import CallerMap, Spawn
from subagents.enforce import Enforcer
from subagents.registry import Registry
from subagents.toolfilter import CodeModeLink

agents = Path(args["home"]) / "agents"
agents.mkdir(parents=True)
(agents / "cm-reader.md").write_text("---\nname: cm-reader\ndescription: reads\ntools: read_file, search_files\n"
                                     "---\nRead only.\n")
registry = Registry(None, hermes_home=Path(args["home"]), home=Path(args["user_home"]))
callers = CallerMap()
callers.bind("main-s", "child-s", "sa-1", Spawn(registry.find("cm-reader"), "cm-reader", None))
out = {"attached": CodeModeLink(Enforcer(registry, callers).tool_filter).attach()}
for who, session in (("child", "child-s"), ("main", "main-s")):
    tools = model_tools.get_tool_definitions(quiet_mode=True, session_id=session)
    out[who + "_list"] = [t["function"]["name"] for t in tools]
    found = json.loads(model_tools.handle_function_call("tool_search", {"queries": ["session_search"]},
                                                        session_id=session))
    out[who + "_search"] = sorted({m for r in found.get("results", []) for m in r.get("matches", [])})
print("CM_SA_JSON=" + json.dumps(out))
'''


LATE_DRIVER = r'''
import importlib.abc, importlib.util, json, os, sys
args = json.loads(sys.argv[1])
os.environ["HERMES_HOME"] = args["home"]


class Patched(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        found = args["modules"].get(name)
        return importlib.util.spec_from_file_location(name, found) if found else None


sys.meta_path.insert(0, Patched())
import codemode
from subagents.toolfilter import CodeModeLink


def keep(session_id, tools):
    return tools


link = CodeModeLink(keep)
out = {"model_tools_loaded_first": "model_tools" in sys.modules, "early": link.attach()}
import model_tools

link.hook()  # the next pre_llm_call / subagent_start
out["late"] = link.attach()
out["in_hook"] = keep in model_tools._TOOL_FILTERS
print("CM_SA_JSON=" + json.dumps(out))
'''


def _digest(root: Path, targets: list[str]) -> dict:
    return {rel: hashlib.sha256((root / rel).read_bytes()).hexdigest() for rel in targets}


def _run_patched(hermes_runtime, tmp_path, driver_source: str) -> dict:
    """Run ``driver_source`` in a fresh Hermes interpreter over a patched temporary copy; the installed
    Hermes must stay byte-identical."""
    from codemode import patcher

    checkout = Path(hermes_runtime["checkout"])
    targets = re.findall(r"^\+\+\+ b/(\S+)", PATCH.read_text(), re.M)
    live = _digest(checkout, targets)
    try:
        root = tmp_path / "hermes-copy"
        for rel in targets:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(stock_file(checkout / rel, rel), root / rel)
        patcher.apply(root)
        home, user_home, scratch = tmp_path / "driver-home", tmp_path / "driver-user", tmp_path / "driver-tmp"
        user_home.mkdir()
        scratch.mkdir()
        driver = tmp_path / "driver.py"
        driver.write_text(driver_source)
        payload = json.dumps({"home": str(home), "user_home": str(user_home),
                              "modules": {rel[:-3].replace("/", "."): str(root / rel) for rel in targets}})
        env = {**os.environ, "HOME": _RUNNER_HOME, "TMPDIR": str(scratch), "TMP": str(scratch), "TEMP": str(scratch)}
        env.pop("HERMES_HOME", None)
        if os.environ.get("_HERMES_TESTS_RUNNER_HOME"):
            env["HERMES_HOME"] = os.environ["_HERMES_TESTS_RUNNER_HOME"]

        proc = subprocess.run(["bash", str(REPO / "scripts" / "hermes-python.sh"), str(driver), payload], cwd=REPO,
                              env=env, capture_output=True, text=True, timeout=600)
    finally:
        assert _digest(checkout, targets) == live, "the installed Hermes was modified"

    found = re.search(r"^CM_SA_JSON=(.*)$", proc.stdout, re.M)
    assert found, "driver failed (exit %d): %s" % (proc.returncode, proc.stderr[-1500:])
    return json.loads(found.group(1))


def test_typed_childs_forbidden_tools_are_hidden_from_its_list_and_tool_search_only(hermes_runtime, tmp_path):
    out = _run_patched(hermes_runtime, tmp_path, DRIVER)

    assert out["attached"] is True
    assert "read_file" in out["child_list"] and "terminal" not in out["child_list"]
    assert "write_file" not in out["child_list"]
    assert {"terminal", "write_file", "read_file"} <= set(out["main_list"])
    assert "session_search" not in out["child_search"] and "session_search" in out["main_search"]


def test_link_attached_before_model_tools_loads_retries_until_the_filter_reaches_the_hook(hermes_runtime, tmp_path):
    out = _run_patched(hermes_runtime, tmp_path, LATE_DRIVER)

    assert out["model_tools_loaded_first"] is False and out["early"] is False
    assert out["late"] is True and out["in_hook"] is True
