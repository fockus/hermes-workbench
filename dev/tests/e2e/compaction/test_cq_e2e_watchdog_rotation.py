"""The watchdog follows Hermes's session-id rotation at compaction (Astra review round 1, keep-going on_run_start).

A real in-process agent with a session store and ``compression.in_place: false`` compacts mid-run, and
Hermes rotates the session to a child id; the run then repeats one failing command. The watchdog that
started under the first id stops the run under the new one. Fakes: the main model (a local endpoint),
the summary model ``call_llm``, the clock the watchdog reads. No paid model is called.
"""

import cq_contract as cq
from cq_e2e_host import SUMMARY, big_files, hermes_home, loaded_module, new_agent, scripted
from cq_fake_provider import FakeProvider

FAILING = "python3 -c \"print('FAIL: test_rotation'); raise SystemExit(1)\""


def until_stopped(step, limit=12):
    def act(messages):
        tools = [m for m in messages if m.get("role") == "tool"]
        return {"content": "Stopped by the watchdog."} if tools and "watchdog:" in str(tools[-1]["content"]) else step
    return [act] * limit


def test_a_rotated_run_is_still_watched(monkeypatch, tmp_path):
    import hermes_cli.plugins as host_plugins
    from hermes_state import SessionDB

    home = hermes_home(monkeypatch, tmp_path, config="compression:\n  in_place: false\n",
                       plugin_entries="    keep-going:\n      settings:\n        watchdog:\n          enabled: true\n"
                                      "          stuck_turns: 3\n")
    plugin = loaded_module("keep-going")
    monkeypatch.setattr(plugin, "_run_budget_seconds", lambda: None)
    files = big_files(tmp_path / "work", 9)
    steps = [{"tool": "read_file", "args": {"path": str(p)}} for p in files]
    try:
        with FakeProvider(scripted(steps + until_stopped({"tool": "terminal", "args": {"command": FAILING}}))) \
                as provider, cq.fake_llm(lambda n, kwargs: cq.llm_response(SUMMARY)):
            agent = new_agent(provider, "e2e-rot", session_db=SessionDB(db_path=home / "state.db"))
            messages = agent.run_conversation("Read the parts, then make the test pass.",
                                              conversation_history=[])["messages"]
    finally:
        host_plugins._reset_plugin_managers_for_tests()

    assert agent.session_id != "e2e-rot", "the compaction rotated the session id"
    tools = [str(m.get("content")) for m in messages if m.get("role") == "tool"]
    assert any("watchdog: Stopped as stuck" in t and "FAIL: test_rotation" in t for t in tools), tools[-3:]
