"""Nested calls go through the agent's own authorized dispatch (Astra review round 2, majors
nested.py:73/77/87/94, bridge.py:97/108).

Every nested call of an agent-bound script runs the stock order of
``agent.tool_executor._run_agent_tool_execution_middleware``: request middleware, scope (the
deferred-argument probe), plugin pre_tool_call hooks behind one authorization gate per codemode
call, the pruned-argument check, guardrails, then the checkpoint preflight and the one dispatch;
its result is classified and observed by the agent's own guardrail code. Real AIAgent turns with a
mocked model client (cm_stock.agent_turn), real registry, hooks and guardrail controller.
"""

import json
import threading
import time

import pytest
from cm_stock import StockHermes, agent_turn, model_call, tool_results

TRY_EACH = '''
out = []
for arg in %r:
    try:
        r = await tools.%s(%s=arg)
        out.append("ran")
    except Exception as e:
        out.append("refused: " + str(e))
out
'''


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


def guardrails(**config):
    from agent.tool_guardrails import LoopCapConfig, ToolCallGuardrailConfig, ToolCallGuardrailController

    searches = config.pop("searches", None)
    caps = LoopCapConfig(max_web_searches=searches) if searches else LoopCapConfig()
    return ToolCallGuardrailController(ToolCallGuardrailConfig(loop_caps=caps, **config))


def nested(turn):
    return json.loads(json.loads(tool_results(turn)[-1])["result_json"])


def gate_hook(kw):
    query = (kw.get("args") or {}).get("query")
    if query == "blocked":
        return {"action": "block", "message": "blocked by policy"}
    if query == "rewrite":
        return {"action": "modify", "args": {"query": "rewritten"}}
    return None


def test_hooks_run_before_guardrails_so_a_refusal_is_free_and_a_rewrite_is_charged_once(hermes, monkeypatch,
                                                                                      tmp_path):
    hermes.add_hook("pre_tool_call", lambda **kw: gate_hook(kw))
    queries = ["blocked", "rewrite", "q3"]
    direct_ran, nested_ran = [], []
    record(monkeypatch, "web_search", direct_ran)
    agent_turn(tmp_path / "direct", ["web"], [[model_call("d%d" % i, "web_search", {"query": q})]
                                             for i, q in enumerate(queries)],
               prepare=lambda agent: setattr(agent, "_tool_guardrails", guardrails(searches=2)))
    record(monkeypatch, "web_search", nested_ran)

    _, turn = agent_turn(tmp_path / "nested", ["web", "codemode"],
                         [[model_call("c1", "codemode", {"code": TRY_EACH % (queries, "web_search", "query")})]],
                         prepare=lambda agent: setattr(agent, "_tool_guardrails", guardrails(searches=2)))
    verdicts = nested(turn)

    assert [a["query"] for a in nested_ran] == [a["query"] for a in direct_ran] == ["rewritten", "q3"]
    assert verdicts[0].startswith("refused") and "blocked by policy" in verdicts[0] and verdicts[1:] == ["ran"] * 2


def test_each_refusal_emits_one_terminal_event_with_stocks_error_type(hermes, monkeypatch, tmp_path):
    events = []
    hermes.add_hook("pre_tool_call", lambda **kw: gate_hook(kw))
    hermes.add_hook("post_tool_call", lambda **kw: events.append(kw))
    record(monkeypatch, "web_search", [])

    agent_turn(tmp_path / "nested", ["web", "codemode"],
               [[model_call("c1", "codemode", {"code": TRY_EACH % (["blocked", "q2", "q3"], "web_search", "query")})]],
               prepare=lambda agent: setattr(agent, "_tool_guardrails", guardrails(searches=1)))
    searches = [(e["args"]["query"], e.get("status"), e.get("error_type")) for e in events
                if e["tool_name"] == "web_search"]

    assert searches == [("blocked", "blocked", "plugin_block"), ("q2", "ok", None),
                        ("q3", "blocked", "guardrail_block")]


def test_an_invalid_deferred_argument_is_refused_with_one_scope_block_event(hermes, fake_tools, tmp_path):
    events = []
    hermes.add_hook("post_tool_call", lambda **kw: events.append(kw))
    fake_tools.add("cm_deferred_kind", lambda a: {"kind": a["kind"]},
                   props={"kind": {"type": "string", "enum": ["a", "b"]}}, required=["kind"])

    def prepare(agent):
        agent.valid_tool_names = {"codemode", "tool_call"}

    _, turn = agent_turn(tmp_path / "nested", ["codemode", "cm-fake"],
                         [[model_call("c1", "codemode", {"code": TRY_EACH % (["bogus", "a"], "cm_deferred_kind",
                                                                            "kind")})]], prepare=prepare)
    deferred = [(e["args"].get("kind"), e.get("status"), e.get("error_type")) for e in events
                if e["tool_name"] == "cm_deferred_kind"]

    assert [c["args"] for c in fake_tools.calls] == [{"kind": "a"}]
    assert nested(turn)[1] == "ran" and deferred == [("bogus", "blocked", "tool_scope_block"), ("a", "ok", None)]


def test_a_nested_hard_stop_halts_the_turn_and_no_later_nested_call_starts(hermes, monkeypatch, tmp_path):
    ran = []
    record(monkeypatch, "web_search", ran, fn=lambda a: {"success": False, "message": "backend refused"})

    agent, turn = agent_turn(tmp_path / "nested", ["web", "codemode"],
                             [[model_call("c1", "codemode", {"code": TRY_EACH % (["a", "b", "c", "d"], "web_search",
                                                                                "query")})]],
                             prepare=lambda agent: setattr(agent, "_tool_guardrails", guardrails(
                                 hard_stop_enabled=True, same_tool_failure_halt_after=2)))
    verdicts = nested(turn)

    assert [a["query"] for a in ran] == ["a", "b"]  # success=false is a failure, as stock classifies it
    assert all(v.startswith("refused") for v in verdicts)
    assert agent._tool_guardrail_halt_decision is not None
    assert agent._tool_guardrail_halt_decision.code == "same_tool_failure_halt"


class Checkpoints:
    enabled = True

    def __init__(self):
        self.taken = []

    def new_turn(self):
        return None

    def get_working_dir_for_path(self, path):
        return str(path)

    def ensure_checkpoint(self, folder, reason):
        self.taken.append(reason)


def test_a_nested_edit_gets_the_checkpoint_and_the_pruned_argument_check_of_a_direct_one(hermes, tmp_path):
    from agent.compression_marker import _COMPRESSION_MARKER_PREFIX
    from agent.tool_dispatch_helpers import _context_pruned_argument_paths

    marked = {"path": str(tmp_path / "pruned.txt"), "content": _COMPRESSION_MARKER_PREFIX + " 12 lines]"}
    assert _context_pruned_argument_paths("write_file", marked)  # stock refuses these arguments
    checkpoints = {}

    def prepare(agent, label):
        checkpoints[label] = agent._checkpoint_mgr = Checkpoints()

    agent_turn(tmp_path / "direct", ["file"], [[model_call("d1", "write_file", {
        "path": str(tmp_path / "direct.txt"), "content": "one"})]], prepare=lambda a: prepare(a, "direct"))
    content = marked["content"]  # assembled inside the script: stock refuses the marker in codemode's own code
    code = ("await tools.write_file(path=%r, content='two')\nmarker = %r + %r\n"
            % (str(tmp_path / "nested.txt"), content[:6], content[6:])
            + (TRY_EACH % ([], "write_file", "path=%r, content" % marked["path"])).replace("in []", "in [marker]"))
    _, turn = agent_turn(tmp_path / "nested", ["file", "codemode"], [[model_call("c1", "codemode", {"code": code})]],
                         prepare=lambda a: prepare(a, "nested"))

    assert checkpoints["direct"].taken == ["before write_file"]
    assert checkpoints["nested"].taken == ["before write_file"]
    assert (tmp_path / "nested.txt").read_text() == "two" and not (tmp_path / "pruned.txt").exists()
    assert nested(turn)[0].startswith("refused")


def test_gathered_calls_that_ask_for_approval_prompt_one_at_a_time(hermes, monkeypatch, tmp_path):
    state = {"active": 0, "peak": 0}
    lock = threading.Lock()

    def prompt(**kw):
        if kw.get("tool_name") != "web_search":
            return None
        with lock:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        time.sleep(0.2)  # the user reads the prompt
        with lock:
            state["active"] -= 1
        return None

    hermes.add_hook("pre_tool_call", prompt)
    ran = []
    record(monkeypatch, "web_search", ran)
    code = "import asyncio\nawait asyncio.gather(%s)\n1" % ", ".join(
        "tools.web_search(query='q%d')" % i for i in range(3))

    agent_turn(tmp_path / "nested", ["web", "codemode"], [[model_call("c1", "codemode", {"code": code})]])

    assert len(ran) == 3 and state["peak"] == 1


def test_a_session_end_while_approval_is_pending_never_starts_the_approved_call(hermes, monkeypatch, tmp_path):
    from hermes_cli.lifecycle import invoke_hook

    ran = []
    record(monkeypatch, "web_search", ran)

    def approve_late(**kw):
        if kw.get("tool_name") == "web_search":
            invoke_hook("on_session_finalize", session_id=kw.get("session_id"))  # the session ends meanwhile
        return None  # then the user approves

    hermes.add_hook("pre_tool_call", approve_late)

    _, turn = agent_turn(tmp_path / "nested", ["web", "codemode"],
                         [[model_call("c1", "codemode", {"code": "await tools.web_search(query='late')"})]])

    assert ran == [] and "session ended" in json.loads(tool_results(turn)[-1])["error"]
