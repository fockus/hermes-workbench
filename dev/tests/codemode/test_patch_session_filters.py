"""Task 12, session filters (REQ-024, REQ-036): the core tool-list hook patch and ``codemode.register_tool_filter``.

The patch is applied only to a temporary copy of the Hermes files it names; the patched copy runs in a
fresh Hermes interpreter (``scripts/hermes-python.sh``) whose finder serves those modules from the copy.
The installed Hermes is only read.
"""

import json
import os
import re
import subprocess

import pytest
from cm_patch_fakes import REPO, _RUNNER_HOME, copy_fixture  # noqa: F401  (registers the `copy` fixture)

DRIVER = r'''
import importlib.abc, importlib.util, json, os, sys
args = json.loads(sys.argv[1])
os.environ["HERMES_HOME"] = args["home"]


class Patched(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        found = args["modules"].get(name)
        return importlib.util.spec_from_file_location(name, found) if found else None


sys.meta_path.insert(0, Patched())
import model_tools
import codemode
from codemode import patcher

state = {"hide": True, "hide_d": False}


def hide(session_id, tools):
    if (session_id == "S-A" and state["hide"]) or (session_id == "S-D" and state["hide_d"]):
        return [t for t in tools if t["function"]["name"] not in args["hide"]]
    return tools


def names(defs):
    return [d["function"]["name"] for d in defs]


defs = model_tools.get_tool_definitions
out = {"hook_present": patcher.hook_present(), "registered": codemode.register_tool_filter(hide)}
out["list_a"] = names(defs(quiet_mode=True, session_id="S-A"))
out["catalog_a"] = names(defs(quiet_mode=True, skip_tool_search_assembly=True, session_id="S-A"))
state["hide"] = False  # the filter changes its mind: the session keeps what it saw first
out["list_a_again"] = names(defs(quiet_mode=True, session_id="S-A"))
out["catalog_a_again"] = names(defs(quiet_mode=True, skip_tool_search_assembly=True, session_id="S-A"))
state["hide"] = True
out["list_b"] = names(defs(quiet_mode=True, session_id="S-B"))
out["catalog_b"] = names(defs(quiet_mode=True, skip_tool_search_assembly=True, session_id="S-B"))
state["hide"] = False
search = {"queries": [args["deferred"]]}
for session in ("S-A", "S-B"):
    found = json.loads(model_tools.handle_function_call("tool_search", search, session_id=session))
    out["search_" + session[-1].lower()] = sorted({m for r in found.get("results", []) for m in r.get("matches", [])})
# quiet_mode=False caches nothing: the session's answer per tool stays fixed all the same
out["loud_d"] = names(defs(session_id="S-D"))
state["hide_d"] = True
out["loud_d_again"] = names(defs(session_id="S-D"))
# the stock entry expires (check_fn verdict window) and the recompute no longer has read_file
out["fresh_c"] = names(defs(quiet_mode=True, session_id="S-C"))
stock_compute = model_tools._compute_tool_definitions
model_tools._compute_tool_definitions = lambda *a, **k: [
    t for t in stock_compute(*a, **k) if t["function"]["name"] != "read_file"]
for k in list(model_tools._tool_defs_cache):
    model_tools._tool_defs_expiry[k] = 0.0
out["expired_c"] = names(defs(quiet_mode=True, session_id="S-C"))
print("CM_PATCH_JSON=" + json.dumps(out))
'''


def test_foreign_filter_hides_a_tool_for_its_session_in_list_and_tool_search(copy, tmp_path):
    from codemode import patcher

    root, targets = copy
    patcher.apply(root)
    modules = {rel[:-3].replace("/", "."): str(root / rel) for rel in targets}
    home = tmp_path / "driver-home"
    home.mkdir()
    driver = tmp_path / "driver.py"
    driver.write_text(DRIVER)
    # read_file is in the assembled list; session_search is deferred, so only tool_search finds it
    payload = json.dumps({"home": str(home), "modules": modules, "hide": ["read_file", "session_search"],
                          "deferred": "session_search"})
    env = {**os.environ, "HOME": _RUNNER_HOME}
    env.pop("HERMES_HOME", None)
    if os.environ.get("_HERMES_TESTS_RUNNER_HOME"):
        env["HERMES_HOME"] = os.environ["_HERMES_TESTS_RUNNER_HOME"]
    proc = subprocess.run(["bash", str(REPO / "scripts" / "hermes-python.sh"), str(driver), payload], cwd=REPO,
                          env=env, capture_output=True, text=True, timeout=600)
    found = re.search(r"^CM_PATCH_JSON=(.*)$", proc.stdout, re.M)
    assert found, "driver failed (exit %d): %s" % (proc.returncode, proc.stderr[-1500:])
    out = json.loads(found.group(1))

    assert out["hook_present"] is True and out["registered"] is True
    assert "read_file" not in out["list_a"] and "read_file" not in out["catalog_a"]
    assert out["list_a_again"] == out["list_a"] and out["catalog_a_again"] == out["catalog_a"]
    assert "read_file" in out["list_b"] and "read_file" in out["catalog_b"]
    assert "session_search" not in out["search_a"] and "session_search" not in out["catalog_a"]
    assert "session_search" in out["search_b"] and "session_search" in out["catalog_b"]
    assert "read_file" in out["loud_d"] and out["loud_d_again"] == out["loud_d"]
    assert "read_file" in out["fresh_c"] and "read_file" not in out["expired_c"]


AGENT_DRIVER = r'''
import importlib.abc, importlib.util, json, os, sys
from unittest.mock import patch
args = json.loads(sys.argv[1])
os.environ["HERMES_HOME"] = args["home"]


class Patched(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        found = args["modules"].get(name)
        return importlib.util.spec_from_file_location(name, found) if found else None


sys.meta_path.insert(0, Patched())
from pathlib import Path
import model_tools
import codemode
from agent.tool_executor import _tool_search_scoped_names
from hermes_cli import lifecycle
from tools import delegate_tool

bound, state, owner, child_scope = set(), {"raise": True}, [], []
hide_names = set(args["hide"])


def hide(session_id, tools):  # hides for S-A and for every child its parent's plugin bound
    if session_id in bound:
        child_scope.append(model_tools._is_delegated_child_context())
    if session_id == "S-A" or session_id in bound:
        return [t for t in tools if t["function"]["name"] not in hide_names]
    return tools


def flaky(session_id, tools):
    if session_id == "S-E" and state["raise"]:
        raise RuntimeError("the filter's own state is not ready")
    return tools


class Owner:
    def on_unload(self, callback):
        owner.append(callback)


def names(defs):
    return [d["function"]["name"] for d in defs]


def bridge_text(defs):
    return json.dumps([d for d in defs if d["function"]["name"] == "tool_search"])


defs = model_tools.get_tool_definitions
out = {"registered": codemode.register_tool_filter(hide), "flaky": codemode.register_tool_filter(flaky)}
out["ts_a"], out["ts_b"] = bridge_text(defs(quiet_mode=True, session_id="S-A")), bridge_text(
    defs(quiet_mode=True, session_id="S-B"))
out["list_e"] = names(defs(quiet_mode=True, session_id="S-E"))
state["raise"] = False
out["list_e_again"] = names(defs(quiet_mode=True, session_id="S-E"))

home = Path(args["home"])
(home / "logs").mkdir(parents=True, exist_ok=True)
with patch("agent.process_bootstrap.OpenAI"), patch("run_agent._hermes_home", home), \
        patch("agent.model_metadata.fetch_model_metadata", return_value={}):
    from run_agent import AIAgent

    def agent(session):
        return AIAgent(api_key="k", base_url="https://openrouter.ai/api/v1", quiet_mode=True, skip_context_files=True,
                       skip_memory=True, enabled_toolsets=args["toolsets"], session_id=session)

    main_a, main_b = agent("S-A"), agent("S-B")
    real_invoke = lifecycle.invoke_hook

    def invoke(name, **kw):
        if name == "subagent_start":
            bound.add(kw.get("child_session_id"))
        return real_invoke(name, **kw)

    with patch.object(lifecycle, "invoke_hook", invoke):
        child = delegate_tool._build_child_agent(0, "goal", None, args["toolsets"], None, 5, 1, main_b)
        os.environ["HERMES_KANBAN_TASK"] = "t-cm"  # a child spawned inside a kanban worker
        try:
            kanban_child = delegate_tool._build_child_agent(0, "goal", None, args["toolsets"], None, 5, 1, main_b)
        finally:
            os.environ.pop("HERMES_KANBAN_TASK")
out["kanban_child"] = names(kanban_child.tools)
out["child_scope"] = child_scope
from types import SimpleNamespace
found = model_tools._dispatch_bridge_tool("tool_search", {"queries": ["session_search"]}, None, None,
                                          SimpleNamespace(turn_id="t", tool_call_id="c"))  # no session_id field
out["search_no_session_field"] = sorted(
    {m for r in json.loads(found[0]).get("results", []) for m in r.get("matches", [])})
out["agent_a"], out["agent_b"] = sorted(main_a.valid_tool_names), sorted(main_b.valid_tool_names)
out["agent_a_tools"] = names(main_a.tools)
out["child"], out["child_bound"] = names(child.tools), child.session_id in bound
out["scoped_a"], out["scoped_b"] = sorted(_tool_search_scoped_names(main_a)), sorted(_tool_search_scoped_names(main_b))
from tools.mcp_tool_agent import refresh_agent_mcp_tools
refresh_agent_mcp_tools(main_a)  # the between-turns / compaction rebuild
out["refreshed_a"] = names(main_a.tools)

codemode.register_tool_filter(hide, owner=Owner())
for callback in owner:  # the owner unloads
    callback()
out["after_unload"] = names(defs(quiet_mode=True, session_id="S-A"))
out["filters_left"] = [getattr(f, "__name__", "") for f in model_tools._TOOL_FILTERS]
print("CM_PATCH_JSON=" + json.dumps(out))
'''


def _drive(copy, tmp_path, driver: str, payload: dict) -> dict:
    from codemode import patcher

    root, targets = copy
    patcher.apply(root)
    modules = {rel[:-3].replace("/", "."): str(root / rel) for rel in targets}
    home = tmp_path / "driver-home"
    home.mkdir()
    script = tmp_path / "driver.py"
    script.write_text(driver)
    env = {**os.environ, "HOME": _RUNNER_HOME}
    env.pop("HERMES_HOME", None)
    if os.environ.get("_HERMES_TESTS_RUNNER_HOME"):
        env["HERMES_HOME"] = os.environ["_HERMES_TESTS_RUNNER_HOME"]
    proc = subprocess.run(["bash", str(REPO / "scripts" / "hermes-python.sh"), str(script),
                           json.dumps({"home": str(home), "modules": modules, **payload})],
                          cwd=REPO, env=env, capture_output=True, text=True, timeout=600)
    found = re.search(r"^CM_PATCH_JSON=(.*)$", proc.stdout, re.M)
    assert found, "driver failed (exit %d): %s" % (proc.returncode, proc.stderr[-2500:])
    return json.loads(found.group(1))


@pytest.fixture
def agent_run(copy, tmp_path):
    return _drive(copy, tmp_path, AGENT_DRIVER, {"hide": ["read_file", "session_search"],
                                                 "toolsets": ["file", "session_search", "terminal"]})


def test_the_tool_search_listing_is_built_from_the_filtered_catalog(agent_run):
    assert "session_search" in agent_run["ts_b"]
    assert "session_search" not in agent_run["ts_a"]


def test_a_raising_filter_hides_what_it_had_not_decided_and_is_asked_again(agent_run):
    assert "read_file" not in agent_run["list_e"]
    assert "read_file" in agent_run["list_e_again"]


def test_an_agent_tool_list_and_its_tool_call_scope_follow_its_session_filters(agent_run):
    assert "read_file" not in agent_run["agent_a"] and "read_file" not in agent_run["agent_a_tools"]
    assert "read_file" in agent_run["agent_b"]
    assert "session_search" not in agent_run["scoped_a"] and "session_search" in agent_run["scoped_b"]


def test_a_child_is_filtered_only_after_its_parent_plugins_bound_it(agent_run):
    assert agent_run["child_bound"] is True
    assert "read_file" not in agent_run["child"] and "terminal" in agent_run["child"]


def test_a_filter_is_dropped_with_its_session_answers_when_its_owner_unloads(agent_run):
    assert "hide" not in agent_run["filters_left"]
    assert "read_file" in agent_run["after_unload"]


def test_a_rebuild_of_the_agent_tool_list_keeps_its_session_filters(agent_run):
    assert "read_file" not in agent_run["refreshed_a"] and "terminal" in agent_run["refreshed_a"]


def test_a_filtered_child_in_a_kanban_worker_gets_no_kanban_lifecycle_tools(agent_run):
    assert agent_run["child_scope"] and all(agent_run["child_scope"])  # filtered in the child's own scope
    assert "read_file" not in agent_run["kanban_child"]
    assert not [n for n in agent_run["kanban_child"] if n.startswith("kanban_")]


def test_a_bridge_call_without_a_session_id_field_reads_no_catalog(agent_run):
    assert "session_search" not in agent_run["search_no_session_field"]
