"""Contract checks: one delegation path, safe degradation, orchestrator modes, SOUL block, console."""

from __future__ import annotations

import copy
import os
import time

from sa_contract_harness import CFG, require, violated
from sa_contract_stock import llm_context, pre_tool_call, spawn, stop

MAIN = "main"
DELEGATION_WORDS = ("delegat", "spawn", "subagent")


def check_req_001(load, env, monkeypatch=None) -> None:
    req = "REQ-001"
    s = load()
    extra = [n for n in s.ctx.tools if any(w in n.lower() for w in DELEGATION_WORDS)]
    require(req, not extra, "a second delegation tool is registered: %s" % extra)
    params = s.provider(req).task_parameters(CFG) or {}
    require(req, {"agent_type", "name"} <= set(params),
            "delegate_task gains no agent_type/name parameters (got %s)" % sorted(params))
    require(req, params == (s.provider(req).task_parameters(CFG) or {}), "task_parameters is not deterministic")


def check_req_033(load, env, monkeypatch) -> None:
    req = "REQ-033"
    import hermes_cli.kanban_db as kb
    import tools.delegate_tool as dt
    from agent.delegation_provider import DelegationProvider

    require(req, load().registered > 0, "the plugin registers nothing even on a matching Hermes")
    schema = copy.deepcopy(dt.DELEGATE_TASK_SCHEMA)
    del schema["parameters"]["properties"]["subagent_id"]
    breaks = {
        "delegate_task lost `subagent_id`": lambda mp: mp.setattr(dt, "DELEGATE_TASK_SCHEMA", schema),
        "DelegationProvider lost task_parameters": lambda mp: mp.delattr(DelegationProvider, "task_parameters"),
        "kanban_db lost claim_task": lambda mp: mp.delattr(kb, "claim_task"),
    }
    for label, apply in breaks.items():
        with monkeypatch.context() as mp:
            apply(mp)
            env.warnings.clear()
            s = load()
            require(req, s.registered == 0, "%s, yet the plugin still registered extensions" % label)
            require(req, env.warnings, "%s, yet no warning was given" % label)


def _turn(s, message: str, turn: str) -> None:
    """A new user turn: Hermes fires pre_llm_call before the turn's tool calls."""
    llm_context(s, MAIN, message)


def check_req_002(load, env, monkeypatch=None) -> None:
    req = "REQ-002"
    s = load({"orchestrator_mode": "balanced"})
    _turn(s, "what does the README say?", "t1")
    reads = [pre_tool_call(s, "read_file", {"path": "README.md"}, MAIN, "t1") for _ in range(4)]
    require(req, all(c.action is None for c in reads[:3]), "the main agent cannot make three read-only calls")
    require(req, reads[3].action == "block", "a fourth read-only call of the main agent is not blocked")
    _turn(s, "fix the README typo", "t2")
    for tool, args in (("write_file", {"path": "README.md", "content": "x"}), ("terminal", {"command": "ls"})):
        call = pre_tool_call(s, tool, args, MAIN, "t2")
        require(req, call.action == "block", "the main agent's %s is not blocked" % tool)
        require(req, "delegat" in (call.message or "").lower(), "the %s block carries no delegate hint" % tool)
    call = pre_tool_call(s, "delegate_task", {"tasks": [{"goal": "fix the typo"}]}, MAIN, "t2")
    require(req, call.action is None, "delegate_task itself is blocked for the main agent")


def check_req_003(load, env, monkeypatch=None) -> None:
    req = "REQ-003"
    s = load({"orchestrator_mode": "balanced"})
    edit = {"path": "README.md", "content": "x"}
    _turn(s, "do it yourself: fix the README typo", "t1")
    require(req, pre_tool_call(s, "write_file", edit, MAIN, "t1").action is None,
            "\"do it yourself\" does not let the main agent edit")
    _turn(s, "now update the changelog", "t2")
    require(req, pre_tool_call(s, "write_file", edit, MAIN, "t2").action == "block",
            "the lift outlives the one task it was given for")


def check_req_004(load, env, monkeypatch=None) -> None:
    req = "REQ-004"
    edit = {"path": "a.txt", "content": "x"}
    expect = {None: ("block", None), "balanced": ("block", None), "strict": ("block", "block"),
              "off": (None, None)}
    for mode, (want_edit, want_read) in expect.items():
        s = load({} if mode is None else {"orchestrator_mode": mode})
        _turn(s, "look at a.txt", "t1")
        got = (pre_tool_call(s, "write_file", edit, MAIN, "t1").action,
               pre_tool_call(s, "read_file", {"path": "a.txt"}, MAIN, "t1").action)
        require(req, got == (want_edit, want_read),
                "mode %s: edit/read verdicts %s, expected %s" % (mode or "default", got, (want_edit, want_read)))
        call = pre_tool_call(s, "delegate_task", {"tasks": [{"goal": "g"}]}, MAIN, "t1")
        require(req, call.action is None, "mode %s blocks delegate_task" % (mode or "default"))


def _soul_block(text: str) -> tuple:
    lines = text.splitlines()
    marks = [i for i, ln in enumerate(lines) if ln.strip().startswith("<!--") and "orchestrator" in ln.lower()]
    return marks, lines


def check_req_005(load, env, monkeypatch=None) -> None:
    req = "REQ-005"
    soul = env.hermes_home / "SOUL.md"
    soul.write_text("# My soul\nBe kind to the user.\n", encoding="utf-8")
    brick = (load().module("orchestrator").render_soul_brick() or "").strip()
    require(req, all(w in brick.lower() for w in ("delegat", "verif", "console")),
            "the Orchestrator brick lacks the delegation, verification or console rules")
    for _ in range(2):
        load().fire("on_session_start", session_id="s1", platform="cli")
    text = soul.read_text(encoding="utf-8")
    require(req, "Be kind to the user." in text, "the user's SOUL.md text was not preserved")
    require(req, text.count(brick) == 1, "SOUL.md holds the Orchestrator block %d times" % text.count(brick))
    marks, lines = _soul_block(text)
    require(req, len(marks) >= 2, "the Orchestrator block is not between markers")
    stale = "\n".join([*lines[: marks[0] + 1], "STALE RULES", *lines[marks[-1]:]]) + "\n"
    soul.write_text(stale, encoding="utf-8")
    load().fire("on_session_start", session_id="s2", platform="cli")
    text = soul.read_text(encoding="utf-8")
    require(req, "STALE RULES" not in text and text.count(brick) == 1, "a changed block is not rewritten")
    before = soul.stat().st_mtime_ns, text
    load().fire("on_session_start", session_id="s3", platform="cli")
    require(req, (soul.stat().st_mtime_ns, soul.read_text(encoding="utf-8")) == before,
            "an unchanged block is rewritten")


def _console(env, text: str):
    env.bank.mkdir(exist_ok=True)
    path = env.bank / "orchestrator-console.md"
    path.write_text(text, encoding="utf-8")
    return path


def check_req_006(load, env, monkeypatch=None) -> None:
    req = "REQ-006"
    _console(env, "# Console CONSOLE-HEAD-006\n" + "track line\n" * 900 + "CONSOLE-TAIL-006\n")
    s = load()
    s.fire("on_session_start", session_id="s1", platform="cli")
    first = llm_context(s, "s1", "hi", first=True)
    require(req, "CONSOLE-HEAD-006" in first, "the console is not injected on the first call after start")
    require(req, "CONSOLE-TAIL-006" not in first and len(first.encode()) <= 4000 + 200,
            "the injected console is not capped at 4000 bytes (%d bytes)" % len(first.encode()))
    require(req, "CONSOLE-HEAD-006" not in llm_context(s, "s1", "next"), "the console is injected on every call")
    s.fire("post_compaction", session_id="s1", platform="cli")
    require(req, "CONSOLE-HEAD-006" in llm_context(s, "s1", "after"),
            "the console is not injected after a compaction")


def check_req_007(load, env, monkeypatch=None) -> None:
    req = "REQ-007"
    path = _console(env, "# Console\nnothing running\n")
    s = load()
    s.fire("on_session_start", session_id=MAIN, platform="cli")
    llm_context(s, MAIN, "hi", first=True)
    for n in (1, 2):
        stop(s, MAIN, spawn(s, req, MAIN, "job %d" % n, "sa-07%d" % n))
    lines = [ln for ln in llm_context(s, MAIN, "status?").splitlines() if "console" in ln.lower()]
    require(req, len(lines) == 1, "%d console reminder lines after two returns (expected 1)" % len(lines))
    stop(s, MAIN, spawn(s, req, MAIN, "job 3", "sa-073"))
    path.write_text("# Console\nupdated\n", encoding="utf-8")
    later = time.time() + 30
    os.utime(path, (later, later))
    if any("console" in ln.lower() for ln in llm_context(s, MAIN, "and now?").splitlines()):
        violated(req, "a reminder appears although the console changed after the last return")
