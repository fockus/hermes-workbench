"""Checkers for the summary template, error tails, tail and shrink (REQ-007, 011, 013, 014, 015).

Product surface: the engine (see ``cq_engine_world``), ``compaction.plugin.spill.transform_tool_result``
for spilled failures, and ``compaction.plugin.shrink.shrink_summary(text, cap_tokens=12000) -> str``,
which works on ``## `` sections named as in the stock template plus the engine's own sections.
"""
import json
import re

import cq_checks_spill as spill_checks
import cq_contract as cq
import cq_engine_world as w

CAP = 12000
LOG, HYP = "## Detailed Session Log (oldest first)", "## Unverified / Working Hypotheses"
ACTIONS, JOURNAL = "## Completed Actions", "## Tool Journal"
NEVER_DROP = ("## Goal", "## Constraints & Preferences", "## User Messages", "## Key Decisions",
              "## Current Work", "## Next Step", "## File Index")


def _prompt(engine) -> str:
    return "\n".join(m["content"] for m in engine._build_summary_prompt("CONTENT", 2000, None, "", True))


def check_req_007(p, tmp) -> list:
    engine, v = w.agent_engine(p)
    if engine is None:
        return v
    ours, stock = _prompt(engine), _prompt(w.stock())
    missing = set(re.findall(r"^## .*$", stock, re.M)) - set(re.findall(r"^## .*$", ours, re.M))
    if missing:
        v.append("stock summary sections dropped: %s" % sorted(missing))
    for heading in ("## Current Work", "## Next Step"):
        if not re.search(r"^" + re.escape(heading), ours, re.M):
            v.append("the summary template has no %s section" % heading)
    if "resume" not in w.section(ours, "## Next Step").lower():
        v.append("the Next Step section does not ask for the exact place to resume")
    return v


def _failure(tag: str, code: int) -> str:
    lines = "\n".join("%s-%04d assertion detail for the failing case" % (tag, i) for i in range(1, 2001))
    return json.dumps({"error": "exit status %d" % code, "exit_code": code, "output": lines})


def check_req_011(p, tmp) -> list:
    with cq.hermes_home(tmp) as home:
        spilled = p.spill.transform_tool_result(**spill_checks.hook_kwargs(_failure("S-LINE", 2), "cq-e", "e2"))
        path = cq.spill_path_in(spilled or "", home)
        if path is None:
            return ["the spill hook wrote no file for the failed-output fixture"]
        turns = [{"role": "user", "content": "run the tests"},
                 cq.tool_call("e1", "terminal", {"command": "pytest -q"}), cq.tool_result("e1", _failure("E-LINE", 1)),
                 {"role": "assistant", "content": "the tests failed"}, {"role": "user", "content": "again"},
                 cq.tool_call("e2", "terminal", {"command": "pytest -q -x"}), cq.tool_result("e2", spilled),
                 {"role": "assistant", "content": "failed again"}]
        engine, v = w.agent_engine(p)
        if engine is None:
            return v
        engine.bind_session_state(session_db=None, session_id="cq-e")  # as agent_init binds it (AGR-019)
        with cq.fake_llm(w.ok(), p.engine) as calls:
            engine._generate_summary(turns)
    if not calls:
        return ["no summary call was made"]
    text = cq.prompt_text(calls[0])
    for tag in ("E-LINE", "S-LINE"):
        lost = [i for i in range(1961, 2001) if "%s-%04d" % (tag, i) not in text]
        if lost:
            v.append("%d of the last 40 lines of the %s failure are not passed to the summarizer" % (len(lost), tag))
    if str(path) not in text:
        v.append("the spilled failure's path is not passed to the summarizer")
    return v


def check_req_013(p, tmp) -> list:
    v = []
    for window in (272_000, 1_000_000):
        engine, ev = w.agent_engine(p, window)
        if engine is None:
            return ev
        if engine.tail_token_budget != 25000:
            v.append("window %d: tail budget %s, expected 25000" % (window, engine.tail_token_budget))
    last_user = {"role": "user", "content": "LAST-TURN: read the whole build log"}
    last = [last_user, cq.tool_call("last", "read_file", {"path": "build.log"}),
            cq.tool_result("last", "".join("log line %06d\n" % i for i in range(8000))),
            {"role": "assistant", "content": "LAST-TURN-DONE"}]
    messages = w.history() + last
    with cq.fake_llm(w.ok(), p.engine):
        out = engine.compress(messages, force=True)
    if len(out) >= len(messages):
        v.append("no compaction happened")
    kept_user = any(m.get("role") == "user" and m.get("content") == last_user["content"] for m in out)
    if not kept_user or out[-1].get("content") != "LAST-TURN-DONE":
        v.append("the last complete turn is not kept in the tail")
    calls = [c["id"] for m in out for c in (m.get("tool_calls") or [])]
    if "last" not in calls or not any(m.get("tool_call_id") == "last" for m in out):
        v.append("the last turn's tool call or its result is missing from the tail")
    return v


def _body(tag: str, n_tokens: int) -> str:
    return "".join("%s fact %05d about the run.\n" % (tag, i) for i in range(n_tokens // 8 + 1))


def _actions(n: int) -> list:
    return ["%d. EDIT src/m%03d.py:%d — changed the handler for case %03d %s [tool: patch]"
            % (i, i, i, i, "detail " * 40) for i in range(1, n + 1)]


def _journal(n: int, old_tool: str = "grep_old", recent: int = 20) -> list:
    return ["- %s(pattern=p%03d) ok %s" % (old_tool if i < n - recent else "read_file", i, "x" * 200)
            for i in range(n)]


def summary(**extra) -> str:
    parts = ["%s\n%s" % (h, "KEEP-%s\n%s" % (h[3:], _body("keep", 200))) for h in NEVER_DROP]
    parts += ["%s\n%s" % (h, body) for h, body in extra.items()]
    return "\n\n".join(parts) + "\n"


def _never_drop(out: str) -> list:
    v = [] if cq.tokens(out) <= CAP else ["shrunk summary is %d tokens, above %d" % (cq.tokens(out), CAP)]
    for h in NEVER_DROP:
        if "KEEP-%s\n%s" % (h[3:], _body("keep", 200)) not in out:
            v.append("never-drop section %s lost content" % h)
    return v


def check_req_014(p, tmp) -> list:
    big = {LOG: _body("log", 8000), HYP: _body("hyp", 8000),
           ACTIONS: "\n".join(_actions(120)), JOURNAL: "\n".join(_journal(200))}
    v = _never_drop(p.shrink.shrink_summary(summary(**big)))
    engine, ev = w.agent_engine(p)
    if engine is None:
        return v + ev
    with cq.fake_llm(w.ok("## Goal\nonly a goal"), p.engine):
        out = engine.compress(w.history(), force=True)
    return v + w.summary_sections(out, "src/f3.py", "user says 3")


def check_req_015(p, tmp) -> list:
    v = []
    hyp, acts, jour = _body("hyp", 2000), "\n".join(_actions(20)), "\n".join(_journal(20))
    out = p.shrink.shrink_summary(summary(**{LOG: _body("log", 9000), HYP: hyp, ACTIONS: acts, JOURNAL: jour}))
    v += _never_drop(out)
    if _body("log", 9000) in out:
        v.append("over the cap the session log was kept whole")
    if hyp not in out or acts not in out or jour not in out:
        v.append("trimming went past the session log although dropping it was enough")
    actions = _actions(150)
    out = p.shrink.shrink_summary(summary(**{LOG: _body("log", 3000), HYP: _body("hyp", 3000),
                                             ACTIONS: "\n".join(actions), JOURNAL: jour}))
    v += _never_drop(out)
    if _body("hyp", 3000) in out:
        v.append("completed actions were rolled up while old hypotheses stayed whole")
    if any(a not in out for a in actions[-30:]):
        v.append("the last 30 completed actions are not kept in detail")
    if actions[0] in out:
        v.append("completed actions older than the last 30 were not rolled into milestones")
    if jour not in out:
        v.append("the tool journal was reduced before the completed actions roll-up sufficed")
    journal, acts30 = _journal(250), "\n".join(_actions(30))
    out = p.shrink.shrink_summary(summary(**{ACTIONS: acts30, JOURNAL: "\n".join(journal)}))
    v += _never_drop(out)
    if acts30 not in out:
        v.append("completed actions were cut although only the tool journal was over budget")
    if journal[0] in out or "grep_old" not in out:
        v.append("older tool-journal entries were not reduced to counts")
    if journal[-1] not in out:
        v.append("the newest tool-journal entry was not kept")
    return v
