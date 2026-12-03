"""Code mode reaches only the tools the calling agent's session was granted (REQ-006, Req 3).

The grant is the calling agent's own: ``valid_tool_names`` of the agent that stock Hermes binds
for its turn (``agent.subagent_lifecycle.bind_subagent_parent``), plus the deferred names its
``tool_call`` bridge may reach. The SDK (stubs, ALL_TOOLS, search_tools, describe_tool) and the
bridge both hold to it; an agent whose grant cannot be read gets a refusal, never every tool.
A call with no agent turn bound (a host call: CLI, tests) keeps the stock tri-state default of
the full registry. The last test drives a real AIAgent turn to show a model-driven call always
runs with its agent bound.
"""

import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from cm_stock import StockHermes


@pytest.fixture
def hermes(monty, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    stock = StockHermes(monkeypatch, "codemode")
    yield stock
    stock.close()


def agent_for(toolsets: list[str]) -> SimpleNamespace:
    """An agent holding exactly what stock Hermes grants a session of ``toolsets``."""
    import model_tools

    names = {d["function"]["name"] for d in model_tools.get_tool_definitions(enabled_toolsets=toolsets,
                                                                               quiet_mode=True)}
    return SimpleNamespace(valid_tool_names=names, enabled_toolsets=toolsets, disabled_toolsets=None)


def platform_agent(platform: str, toolsets: list[str]) -> SimpleNamespace:
    from hermes_cli.tools_config import _get_platform_tools

    return agent_for(sorted(_get_platform_tools({"platform_toolsets": {platform: toolsets}}, platform)))


def run_as(hermes: StockHermes, agent, code: str, session: str) -> dict:
    from agent.subagent_lifecycle import bind_subagent_parent

    with bind_subagent_parent(agent):
        return hermes.call(code, session)


def test_web_platform_cannot_reach_file_or_kanban_tools_through_code(hermes, tmp_path):
    agent = platform_agent("telegram", ["web"])
    victim = tmp_path / "victim.txt"
    victim.write_text("original\n")
    assert "codemode" in agent.valid_tool_names and "write_file" not in agent.valid_tool_names

    listed = run_as(hermes, agent, '[n for n in ALL_TOOLS if "file" in n or "kanban" in n]', "g-web")
    found = run_as(hermes, agent, 'search_tools("file write read kanban")', "g-web")
    described = run_as(hermes, agent, 'describe_tool("tools.read_file")', "g-web")
    wrote = run_as(hermes, agent, "await tools.write_file(path=%r, content='overwritten')" % str(victim), "g-web")
    kanban = run_as(hermes, agent, "await tools.kanban_list()", "g-web")

    assert listed["error"] is None and json.loads(listed["result_json"]) == []
    assert not [n for n in json.loads(found["result_json"]) if "file" in n or "kanban" in n]
    assert "unknown tool tools.read_file" in described["error"]
    assert "write_file" in wrote["error"] and "kanban_list" in kanban["error"]
    assert victim.read_text() == "original\n"


def test_bridge_refuses_an_ungranted_tool_named_directly(hermes, tmp_path):
    base = hermes.module().__name__
    bridge, sdk = (importlib.import_module("%s.%s" % (base, name)) for name in ("bridge", "sdk"))
    Call = importlib.import_module(base + ".repl").Call
    victim = tmp_path / "victim.txt"
    victim.write_text("original\n")
    write = sdk.session_sdk().resolve("tools.write_file")
    grant = platform_agent("telegram", ["web"]).valid_tool_names

    out = bridge.Bridge("g-direct", grant=grant)([Call("tools.write_file", write, (),
                                                       {"path": str(victim), "content": "overwritten"})])

    assert isinstance(out[0], RuntimeError) and "not available in this session" in str(out[0])
    assert victim.read_text() == "original\n"


def test_file_only_session_cannot_reach_skills_list(hermes):
    agent = agent_for(["file"])

    listed = run_as(hermes, agent, "ALL_TOOLS", "g-file")
    skills = run_as(hermes, agent, "await tools.skills_list()", "g-file")

    assert "tools.read_file" in json.loads(listed["result_json"])
    assert "tools.skills_list" not in json.loads(listed["result_json"])
    assert "skills_list" in skills["error"]


def test_child_with_a_narrower_grant_cannot_reach_the_parents_tools(hermes):
    from agent.subagent_lifecycle import bind_subagent_parent

    parent, child = agent_for(["file", "skills"]), agent_for(["file"])
    with bind_subagent_parent(parent):
        before = hermes.call('"tools.skills_list" in ALL_TOOLS', "g-family")
        with bind_subagent_parent(child):
            in_child = hermes.call('"tools.skills_list" in ALL_TOOLS', "g-family")
            refused = hermes.call("await tools.skills_list()", "g-family")
        after = hermes.call('"tools.skills_list" in ALL_TOOLS', "g-family")

    assert [json.loads(r["result_json"]) for r in (before, in_child, after)] == [True, False, True]
    assert "skills_list" in refused["error"]


@pytest.mark.parametrize("names", [None, "read_file", ["read_file", 7]])
def test_unreadable_grant_refuses_to_run(hermes, names):
    agent = SimpleNamespace(valid_tool_names=names, enabled_toolsets=None, disabled_toolsets=None)

    out = run_as(hermes, agent, "ALL_TOOLS", "g-unknown")

    assert out.get("result_json") in (None, "null")
    assert "grant" in out["error"] and "refused" in out["error"]


def test_host_call_without_an_agent_turn_keeps_the_full_registry(hermes):
    out = hermes.call('["tools.read_file" in ALL_TOOLS, "tools.skills_list" in ALL_TOOLS]', "g-host")

    assert json.loads(out["result_json"]) == [True, True]


def _response(content="", tool_calls=None):
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    finish = "tool_calls" if tool_calls else "stop"
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish)], model="m", usage=None)


def test_model_turn_runs_codemode_with_its_agent_bound(hermes, tmp_path):
    """A real AIAgent turn: the model's codemode call sees the agent's own grant, so the
    no-agent default (the full registry) is unreachable from a model turn."""
    import model_tools
    from run_agent import AIAgent

    home = Path(tmp_path / "agent-home")
    (home / "logs").mkdir(parents=True)
    toolsets = ["web", "codemode"]
    with patch("agent.process_bootstrap.OpenAI"), patch("run_agent._hermes_home", home), \
            patch("agent.model_metadata.fetch_model_metadata", return_value={}):
        agent = AIAgent(api_key="k", base_url="https://openrouter.ai/api/v1", quiet_mode=True,
                        skip_context_files=True, skip_memory=True, enabled_toolsets=toolsets)
    assert agent.valid_tool_names == {d["function"]["name"] for d in
                                      model_tools.get_tool_definitions(enabled_toolsets=toolsets, quiet_mode=True)}
    code = '[n for n in ALL_TOOLS if n in ("tools.read_file", "tools.write_file", "tools.web_search")]'
    call = SimpleNamespace(id="call-1", type="function",
                           function=SimpleNamespace(name="codemode", arguments=json.dumps({"code": code})))
    agent.client = MagicMock()
    agent.client.chat.completions.create.side_effect = [_response(tool_calls=[call]), _response("done")]
    agent._cached_system_prompt, agent._use_prompt_caching = "You are helpful.", False
    agent.compression_enabled = agent.save_trajectories = False

    with patch.object(agent, "_persist_session"), patch.object(agent, "_save_trajectory"), \
            patch.object(agent, "_cleanup_task_resources"):
        turn = agent.run_conversation("which tools?")

    results = [m["content"] for m in turn["messages"] if m.get("role") == "tool"]
    assert len(results) == 1, results
    assert json.loads(json.loads(results[0])["result_json"]) == ["tools.web_search"]


def test_an_agent_bound_session_gets_no_plugin_commands_while_a_host_call_keeps_them(hermes):
    from hermes_cli.plugins_context import PluginContext
    from hermes_cli.plugins_manifest import PluginManifest

    ran: list[str] = []
    PluginContext(PluginManifest(name="mbcmd", key="mbcmd"), hermes.manager).register_command(
        "mb-status", lambda raw_args="": ran.append(raw_args) or "bank ok")
    agent = agent_for(["file"])

    bound = run_as(hermes, agent, '[n for n in ALL_TOOLS if n.startswith("commands.")]', "g-cmd")
    called = run_as(hermes, agent, 'await commands.mb_status("--x")', "g-cmd")
    host = hermes.call('[n for n in ALL_TOOLS if n.startswith("commands.")]', "g-cmd-host")
    base = hermes.module().__name__
    bridge, sdk, repl = (importlib.import_module("%s.%s" % (base, name)) for name in ("bridge", "sdk", "repl"))
    command = sdk.build_sdk([], {"mb-status": {}}).resolve("commands.mb_status")
    forged = bridge.Bridge("g-cmd", frozenset({"read_file"}), agent=agent)([repl.Call("commands.mb_status", command, (), {})])

    assert json.loads(bound["result_json"]) == [] and called["error"] and ran == []
    assert json.loads(host["result_json"]) == ["commands.mb_status"]
    assert isinstance(forged[0], Exception) and ran == []


def test_grant_with_tool_call_leaves_the_process_default_tool_list_unchanged(hermes, monkeypatch):
    import model_tools

    agent = agent_for(["web"])
    agent.valid_tool_names = set(agent.valid_tool_names) | {"tool_call"}
    monkeypatch.setattr(model_tools, "_last_resolved_tool_names", ["cm-sentinel"])

    for _ in range(2):  # the second one would hit get_tool_definitions' memo
        out = run_as(hermes, agent, "len(ALL_TOOLS)", "g-side")

    assert out["error"] is None and model_tools._last_resolved_tool_names == ["cm-sentinel"]
