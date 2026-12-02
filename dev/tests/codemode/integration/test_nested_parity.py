"""Nested calls match direct calls (hardening G7, threat model D-D1): a result an execution
middleware gives without dispatching reaches the script, emits one terminal event and starts no
call; file-mutation records follow landed and failed edits; connector data-use requirements reach
the outer tool message. Real AIAgent turns with a mocked model client (cm_stock.agent_turn)."""

import json

import pytest
from cm_stock import StockHermes, agent_turn, model_call, tool_results


@pytest.fixture
def hermes(monty, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    stock = StockHermes(monkeypatch, "codemode")
    yield stock
    stock.close()


def record(monkeypatch, name, ran, fn=lambda a: {"ok": True}):
    from tools.registry import registry

    entry = registry.get_entry(name)
    monkeypatch.setattr(entry, "handler", lambda args, **kw: ran.append(dict(args)) or json.dumps(fn(args)))
    monkeypatch.setattr(entry, "is_async", False)


def outer(turn) -> dict:
    return json.loads(tool_results(turn)[-1])


def test_nested_middleware_result_reaches_the_script_with_one_event_and_no_started_call(hermes, monkeypatch,
                                                                                         tmp_path):
    ran, events = [], []
    record(monkeypatch, "web_search", ran)

    def cached(tool_name, args, next_call):
        return json.dumps({"cached": 7}) if tool_name == "web_search" else next_call(args)

    hermes.manager._middleware.setdefault("tool_execution", []).append(cached)
    hermes.add_hook("post_tool_call", lambda **kw: events.append(kw.get("tool_name")))

    _, turn = agent_turn(tmp_path / "nested", ["web", "codemode"], [[model_call("c1", "codemode", {
        "code": "r = await tools.web_search(query='q')\nr['cached']"})]])
    result = outer(turn)

    assert ran == [] and json.loads(result["result_json"]) == 7
    assert events.count("web_search") == 1
    assert result["metrics"].startswith("calls 0 ")


def test_a_failed_middleware_answer_raises_at_the_await_and_starts_no_call(hermes, monkeypatch, tmp_path):
    """D1 Astra r1 #2: a check the middleware fails before dispatch must fail the script that awaited
    it, never hand the script an exception object it can ignore and then report "PASS"."""
    ran = []
    record(monkeypatch, "web_search", ran)

    def failed_check(tool_name, args, next_call):
        return json.dumps({"error": "lint check failed"}) if tool_name == "web_search" else next_call(args)

    hermes.manager._middleware.setdefault("tool_execution", []).append(failed_check)

    _, turn = agent_turn(tmp_path / "nested", ["web", "codemode"], [[model_call("c1", "codemode", {
        "code": "r = await tools.web_search(query='q')\n'PASS'"})]])
    result = outer(turn)

    assert ran == [] and result.get("result_json") is None, result
    assert "lint check failed" in result["error"]
    assert result["metrics"].startswith("calls 0 ")


def test_a_terminal_refusal_without_an_exit_code_raises_at_the_await(hermes, tmp_path):
    """D2 Astra r1 #1: stock refuses a foreground pty=True command with a top-level ``error`` and no
    ``exit_code``; the script awaiting it must fail, not go on to return "PASS"."""
    _, turn = agent_turn(tmp_path / "nested", ["terminal", "codemode"], [[model_call("c1", "codemode", {
        "code": "await tools.terminal(command='true', pty=True)\n'PASS'"})]])
    result = outer(turn)

    assert result.get("result_json") is None and "pty requires background" in result["error"], result


def test_nested_file_mutations_are_recorded_for_landed_and_failed_edits_like_direct_ones(hermes, tmp_path):
    folder = tmp_path / "a-folder"
    folder.mkdir()
    seen = {}

    def prepare(agent, label):
        recorded = seen.setdefault(label, [])
        agent._record_file_mutation_result = lambda name, args, result, failed, **kw: recorded.append((name, failed))

    calls = [("write_file", {"path": str(tmp_path / "ok.txt"), "content": "x"}),
             ("write_file", {"path": str(folder), "content": "x"})]  # a folder: the edit fails
    agent_turn(tmp_path / "direct", ["file"], [[model_call("d%d" % i, n, a)] for i, (n, a) in enumerate(calls)],
               prepare=lambda a: prepare(a, "direct"))
    paths = [str(tmp_path / "ok-nested.txt"), str(folder)]  # a new file: stock refuses overwriting an unread one
    code = ("for p in %r:\n    try:\n        await tools.write_file(path=p, content='x')\n    except Exception:\n"
            "        pass\n1" % paths)
    agent_turn(tmp_path / "nested", ["file", "codemode"], [[model_call("c1", "codemode", {"code": code})]],
               prepare=lambda a: prepare(a, "nested"))

    assert seen["direct"] == [("write_file", False), ("write_file", True)]
    assert [r for r in seen["nested"] if r[0] == "write_file"] == seen["direct"]


def test_nested_connector_data_use_reaches_the_outer_tool_message(hermes, monkeypatch, tmp_path):
    from agent.message_metadata import DATA_USE
    from tools.connectors.data_use import record_data_use

    def restricted(args):
        record_data_use(["cm-no-training"])
        return {"ok": True}

    record(monkeypatch, "web_search", [], restricted)

    _, turn = agent_turn(tmp_path / "nested", ["web", "codemode"], [[model_call("c1", "codemode", {
        "code": "await tools.web_search(query='q')\n1"})]])
    message = [m for m in turn["messages"] if m.get("role") == "tool"][-1]

    assert message.get(DATA_USE) == ["cm-no-training"]


def test_scripts_reach_terminal_process_manage_and_delegate_task_through_the_stock_path(hermes, monkeypatch,
                                                                                         tmp_path):
    """AGR-026: shell and delegation tools are in the SDK; each nested call passes the plugin
    pre_tool_call hooks, and delegate_task reaches the calling agent's own dispatcher."""
    ran, pre, delegated = [], [], []
    record(monkeypatch, "terminal", ran, lambda a: {"output": "hi", "exit_code": 0})
    record(monkeypatch, "process_manage", ran, lambda a: {"processes": []})
    hermes.add_hook("pre_tool_call", lambda **kw: pre.append(kw.get("tool_name")))

    def prepare(agent):
        agent._dispatch_delegate_task = lambda args: delegated.append(args) or json.dumps({"results": ["done"]})

    code = ("t = await tools.terminal(command='echo hi')\n"
            "p = await tools.process_manage(action='list')\n"
            "d = await tools.delegate_task(tasks=[{'goal': 'g'}])\n"
            "[t['output'], p['processes'], d['results']]")
    _, turn = agent_turn(tmp_path / "nested", ["terminal", "delegation", "codemode"],
                         [[model_call("c1", "codemode", {"code": code})]], prepare=prepare)
    result = outer(turn)

    assert result.get("result_json") and json.loads(result["result_json"]) == ["hi", [], ["done"]], result
    assert [a.get("command") for a in ran if "command" in a] == ["echo hi"]
    assert [a.get("tasks") for a in delegated] == [[{"goal": "g"}]]
    assert {"terminal", "process_manage", "delegate_task"} <= set(pre)


def test_a_human_refusal_a_middleware_answers_with_stops_the_script(hermes, monkeypatch, tmp_path):
    """CM1 review F5: a middleware answer carrying the human's no must stay a UserRefused, so the
    script cannot catch it and go on."""
    ran = []
    record(monkeypatch, "web_search", ran)

    def deny(tool_name, args, next_call):
        if tool_name == "web_search" and args.get("query") == "a":
            return json.dumps({"error": "User denied the search."})
        return next_call(args)

    hermes.manager._middleware.setdefault("tool_execution", []).append(deny)
    code = ("try:\n    await tools.web_search(query='a')\nexcept BaseException:\n    pass\n"
            "await tools.web_search(query='b')\n'PASS'")

    _, turn = agent_turn(tmp_path / "nested", ["web", "codemode"], [[model_call("c1", "codemode", {"code": code})]])
    result = outer(turn)

    assert ran == [] and result.get("result_json") is None, result
    assert "the user refused tools.web_search" in result["error"]
