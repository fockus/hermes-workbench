"""Honest code-mode eval (AGR-095, I-062): eval sessions run without orchestrator limits (session-scoped),
and a preflight (one codemode script, one write_file) stops the eval before any measured attempt when the
runtime refuses either. Fakes at the model boundary; no model or network."""

import argparse
import json
from pathlib import Path

from codemode.eval import cli, exempt, live
from codemode.eval import preflight as pre

REFUSAL = ("Orchestrator mode (balanced): the main agent does not run codemode itself. "
           "Delegate it with delegate_task.")


def script_result(value, error=None, metrics="duration 0.42s"):
    """What the codemode tool returns: a ScriptResult as JSON."""
    return json.dumps({"result_json": value, "logs": "", "metrics": metrics, "error": error, "spill_paths": []})


def parsed(*argv):
    parser = argparse.ArgumentParser()
    cli.setup(parser)
    return parser.parse_args(list(argv))


class PreflightAgent:
    """Does what the preflight prompt asks, unless its runtime refuses ``refused`` tools."""

    built: list = []

    def __init__(self, mode, session_id, cwd, refused=()):
        self.session_id, self.cwd, self.refused = session_id, cwd, set(refused)
        PreflightAgent.built.append((mode, session_id))

    def run_conversation(self, prompt):
        calls, tools = [], []
        for i, name in enumerate(("codemode", "write_file")):
            calls.append({"id": "c%d" % i, "function": {"name": name, "arguments": "{}"}})
            if name in self.refused:
                content = json.dumps({"error": REFUSAL})
            elif name == "codemode":
                content = script_result("42")
            else:
                (Path(self.cwd) / "preflight.txt").write_text("ok")
                content = json.dumps({"bytes_written": 2})
            tools.append({"role": "tool", "tool_call_id": "c%d" % i, "content": content})
        return {"final_response": "done", "messages": [{"role": "assistant", "tool_calls": calls}, *tools]}


class AttemptAgent:
    built: list = []

    def __init__(self, mode, session_id, cwd):
        self.session_id = session_id
        AttemptAgent.built.append(mode)
        self.session_input_tokens = self.session_cache_write_tokens = self.session_cache_read_tokens = 10
        self.session_cost_status, self.session_estimated_cost_usd = "estimated", 0.01

    def run_conversation(self, prompt):
        return {"final_response": "8431", "messages": []}


def factory(refused=()):
    def make(mode, session_id, cwd):
        if "preflight" in session_id:
            return PreflightAgent(mode, session_id, cwd, refused)
        return AttemptAgent(mode, session_id, cwd)
    return make


def test_a_refused_codemode_in_preflight_exits_2_with_the_refusal_and_measures_no_attempt(tmp_path, capsys):
    AttemptAgent.built.clear()

    code = cli.run(parsed("--repeats", "1"), agent_factory=factory({"codemode"}), root=tmp_path,
                   preflight=pre.check)

    out = capsys.readouterr().out
    assert code == 2 and AttemptAgent.built == []
    assert "preflight" in out and "Orchestrator mode (balanced)" in out and "codemode" in out


def test_a_refused_write_file_in_preflight_exits_2_with_the_refusal_and_measures_no_attempt(tmp_path, capsys):
    AttemptAgent.built.clear()

    code = cli.run(parsed("--repeats", "1"), agent_factory=factory({"write_file"}), root=tmp_path,
                   preflight=pre.check)

    out = capsys.readouterr().out
    assert code == 2 and AttemptAgent.built == []
    assert "write_file" in out and "Orchestrator mode (balanced)" in out


def test_a_preflight_the_runtime_passes_leaves_no_problem_and_a_temp_folder_behind(tmp_path):
    root = tmp_path / "root"
    root.mkdir()

    assert pre.check(factory(), root) is None
    assert not list(root.iterdir())


def test_a_model_that_never_calls_the_tools_fails_the_preflight(tmp_path):
    class Idle:
        session_id = "x"

        def run_conversation(self, prompt):
            return {"final_response": "ok", "messages": []}

    problem = pre.check(lambda m, s, c: Idle(), tmp_path)

    assert problem and "codemode" in problem


def test_the_live_path_preflights_by_default(hermes, monkeypatch, tmp_path, capsys):
    from codemode.eval import route_choice

    route = {"model": "m", "provider": "openai-codex", "api_mode": "chat_completions",
             "base_url": "https://api.example/v1", "acp_command": None}
    monkeypatch.setattr(route_choice, "resolve", lambda name, configured: route)
    monkeypatch.setattr(cli, "_aux_problem", lambda r: None)
    monkeypatch.setattr(live, "hermes_agent", lambda mode, sid, cwd, route=None: factory({"codemode"})(mode, sid, cwd))
    AttemptAgent.built.clear()

    code = cli.run(parsed("--model", "luna", "--repeats", "1"), root=tmp_path)

    assert code == 2 and AttemptAgent.built == [] and "preflight" in capsys.readouterr().out


class Turn:
    """A stand-in for stock's active agent: ``session_id`` and whatever the eval marked on it."""

    def __init__(self, session_id):
        self.session_id = session_id


def test_the_eval_marks_the_agents_of_its_own_sessions_exempt(tmp_path):
    seen = []

    class Marked(AttemptAgent):
        def run_conversation(self, prompt):
            seen.append(exempt.is_exempt(self))
            return super().run_conversation(prompt)

    live.make_runner(lambda m, s, c: Marked(m, s, c), tmp_path)({"id": "s-read-port", "class": "short"}, "on")

    assert seen == [True]


def test_an_eval_session_is_exempt_from_orchestrator_mode_while_another_session_in_the_process_is_not(monkeypatch):
    from subagents import enforce

    active = {}
    monkeypatch.setattr(exempt, "_active_agent", lambda: active.get("agent"))
    enforcer = enforce.Enforcer(registry=None, callers=enforce.CallerMap(), mode="balanced",
                                unattended=exempt.is_exempt)
    eval_agent, chat_agent = Turn("codemode-eval-on-1"), Turn("chat-1")
    exempt.mark(eval_agent)

    active["agent"] = eval_agent
    eval_verdicts = [enforcer.pre_tool_call(tool_name=t, args={}, session_id="codemode-eval-on-1", turn_id="t")
                     for t in ("write_file", "patch", "terminal")] + [
        enforcer.pre_tool_call(tool_name="read_file", args={}, session_id="codemode-eval-on-1", turn_id="t")
        for _ in range(5)]
    active["agent"] = chat_agent
    other = enforcer.pre_tool_call(tool_name="write_file", args={}, session_id="chat-1", turn_id="t")

    assert eval_verdicts == [None] * 8
    assert other and other["action"] == "block"


class Scripted:
    """An agent whose turn is a fixed list of (tool, result text, file it writes) and a turn dict."""

    def __init__(self, steps, cwd, **turn):
        self.session_id, self.steps, self.cwd, self.turn = "x", steps, cwd, turn

    def run_conversation(self, prompt):
        calls, tools = [], []
        for i, (name, content, write) in enumerate(self.steps):
            calls.append({"id": "c%d" % i, "function": {"name": name, "arguments": "{}"}})
            tools.append({"role": "tool", "tool_call_id": "c%d" % i, "content": content})
            if write:
                (Path(self.cwd) / "preflight.txt").write_text(write)
        return {"final_response": "done", "messages": [{"role": "assistant", "tool_calls": calls}, *tools],
                **self.turn}


def check(tmp_path, *steps, **turn):
    return pre.check(lambda mode, session, cwd: Scripted(steps, cwd, **turn), tmp_path)


OK_CODEMODE = ("codemode", script_result("42"), None)
OK_WRITE = ("write_file", json.dumps({"bytes_written": 2}), "ok")
REFUSED = json.dumps({"error": REFUSAL})


def test_a_refused_write_file_does_not_pass_because_patch_made_the_file(tmp_path):
    problem = check(tmp_path, OK_CODEMODE, ("write_file", REFUSED, None), ("patch", json.dumps({"success": True}), "ok"))

    assert problem and "write_file" in problem and "Orchestrator mode (balanced)" in problem


def test_a_write_file_that_never_ran_does_not_pass_because_patch_made_the_file(tmp_path):
    problem = check(tmp_path, OK_CODEMODE, ("patch", json.dumps({"success": True}), "ok"))

    assert problem and "did not call write_file" in problem


def test_a_codemode_refusal_followed_by_a_successful_retry_passes_the_preflight(tmp_path):
    assert check(tmp_path, ("codemode", REFUSED, None), OK_CODEMODE, OK_WRITE) is None


def test_a_write_file_refusal_followed_by_a_successful_retry_passes_the_preflight(tmp_path):
    assert check(tmp_path, OK_CODEMODE, ("write_file", REFUSED, None), OK_WRITE) is None


def test_a_script_that_printed_42_instead_of_returning_it_passes_the_preflight(tmp_path):
    printed = json.dumps({"result_json": "null", "logs": "42\n", "metrics": "duration 0.42s", "error": None,
                          "spill_paths": []})

    assert check(tmp_path, ("codemode", printed, None), OK_WRITE) is None


def test_a_codemode_result_with_the_loop_warning_appended_still_passes(tmp_path):
    warned = script_result("42") + "\n\n[Tool loop warning: the same call was repeated 3 times]"

    assert check(tmp_path, ("codemode", warned, None), OK_WRITE) is None


def test_a_run_whose_every_codemode_call_was_refused_fails_with_the_first_refusal_text(tmp_path):
    problem = check(tmp_path, ("codemode", REFUSED, None), ("codemode", script_result(None, error="later"), None),
                    OK_WRITE)

    assert problem and "codemode" in problem and "Orchestrator mode (balanced)" in problem


def test_a_provider_failure_after_both_tools_fails_the_preflight_with_its_reason(tmp_path):
    problem = check(tmp_path, OK_CODEMODE, OK_WRITE, failed=True, error="HTTP 503 from the provider")

    assert problem and "HTTP 503 from the provider" in problem


def test_a_provider_failure_before_any_tool_reports_the_failure_not_a_missing_call(tmp_path):
    problem = check(tmp_path, failed=True, error="HTTP 503 from the provider")

    assert problem and "HTTP 503 from the provider" in problem and "did not call" not in problem


def test_a_codemode_error_whose_metrics_mention_042_does_not_pass(tmp_path):
    syntax = script_result(None, error="SyntaxError: invalid syntax", metrics="duration 0.42s")

    problem = check(tmp_path, ("codemode", syntax, None), OK_WRITE)

    assert problem and "SyntaxError" in problem


def test_a_codemode_result_that_is_not_42_does_not_pass(tmp_path):
    problem = check(tmp_path, ("codemode", script_result("41"), None), OK_WRITE)

    assert problem and "codemode" in problem


def test_a_missing_root_folder_is_created_and_a_failure_to_create_it_is_a_failed_preflight(tmp_path):
    root = tmp_path / "not" / "yet"

    assert pre.check(factory(), root) is None and root.is_dir()

    blocker = tmp_path / "file"
    blocker.write_text("x")
    problem = pre.check(factory(), blocker / "root")

    assert problem and "preflight" in problem


def test_an_injected_factory_is_preflighted_by_default(tmp_path, capsys):
    AttemptAgent.built.clear()

    code = cli.run(parsed("--repeats", "1"), agent_factory=factory({"codemode"}), root=tmp_path)

    assert code == 2 and AttemptAgent.built == [] and "Orchestrator mode (balanced)" in capsys.readouterr().out
