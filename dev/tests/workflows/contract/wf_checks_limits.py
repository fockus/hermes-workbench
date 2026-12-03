"""Checks of limits and budget: REQ-017, 018, 019, 020, 021, 022, 031."""

from __future__ import annotations

import json
import multiprocessing
import os
import re
import time

from wf_contract_fakes import FakeHost, FakeSubagents
from wf_contract_harness import require
from wf_contract_run import deep_find, go, in_thread, result_json, run_text, reap_until_done, runner_pids, script, wait_for

ESTIMATE = re.compile(r"\d[\d,.]*\s*[kKmM]?\s*tokens?\b", re.I)


def fan(n: int, call: str = "parallel") -> str:
    return script("const r = await %s(Array.from({length: %d}, (_, i) => () => agent('fan ' + i, "
                  "{label: 'fan-' + i})))\nreturn r.length" % (call, n))


def check_req_017(load, env, monkeypatch) -> None:
    req = "REQ-017"
    for target in (os, multiprocessing):
        for name in ("cpu_count", "process_cpu_count"):
            if hasattr(target, name):
                monkeypatch.setattr(target, name, lambda: 4)
    plugin = load()
    host = FakeHost(delay=0.3)
    go(req, plugin.engine(host), fan(20))
    require(req, len(host.spawns) == 20 and host.peak == 2,
            "on 4 CPUs %d of 20 agents ran at once, not min(16, 4 - 2) = 2" % host.peak)
    host = FakeHost()
    summary = go(req, plugin.engine(host), script("for (let i = 0; i < 1001; i++) await agent('a' + i)"),
                 timeout=180)
    require(req, len(host.spawns) <= 1000 and summary.status != "done",
            "a run scheduled %d agents past the 1000 cap" % len(host.spawns))
    host = FakeHost(scripts={"rec": script("await workflow('rec')", name="rec")})
    summary = go(req, plugin.engine(host), script("await workflow('rec')"))
    # 2 x 256: a dry-run estimate pass may load the nested workflows too
    require(req, summary.status != "done" and len(host.loads) <= 512 and "256" in run_text(env, summary),
            "a self-nesting workflow loaded %d times without stopping at the 256 nested-call cap (%s)"
            % (len(host.loads), summary.status))
    host = FakeHost()
    big = script("const pad = '%s'\nawait agent('big')\nreturn pad.length" % ("x" * (520 * 1024)))
    try:
        summary = go(req, plugin.engine(host), big)
        ended = summary.status
    except AssertionError:
        raise
    except Exception:  # noqa: BLE001 - an oversized script may be refused by raising
        ended = "failed"
    require(req, not host.spawns and ended != "done", "a script above 512 KiB ran")


def check_req_018(load, env, monkeypatch) -> None:
    req = "REQ-018"
    plugin = load()
    host = FakeHost()
    summary = go(req, plugin.engine(host), fan(12), approved=False)
    require(req, summary.status == "approval_needed" and not host.spawns,
            "a 12-agent run started without asking (%s, %d spawns)" % (summary.status, len(host.spawns)))
    require(req, "12" in summary.text and ESTIMATE.search(summary.text),
            "the question carries no agent count and cost estimate: %r" % summary.text[:300])
    summary = go(req, plugin.engine(host), fan(12), approved=True)
    require(req, len(host.spawns) == 12, "the approved run spawned %d of 12 agents" % len(host.spawns))
    host = FakeHost()
    summary = go(req, plugin.engine(host), fan(3), approved=False)
    require(req, summary.status == "done" and len(host.spawns) == 3,
            "a run within the guideline of 10 asked anyway (%s)" % summary.status)


def check_req_019(load, env, monkeypatch) -> None:
    req = "REQ-019"
    host = FakeHost()
    summary = go(req, load().engine(host), fan(30), entry="cron", approved=False)
    require(req, len(host.spawns) == 10, "an unanswered cron run spawned %d agents, not the guideline 10"
            % len(host.spawns))
    text = run_text(env, summary)
    require(req, re.search(r"drop|cut|skip", text, re.I) and "20" in text,
            "the run does not log the 20 dropped agents")
    host = FakeHost(answers={"plan": {"ok": True, "text": json.dumps(list(range(30)))}})
    planned = script("const plan = await agent('plan', {label: 'plan', schema: {type: 'array', items: {type: 'integer'}}})"
                     "\nawait parallel(plan.map(i => () => agent('w ' + i)))")
    summary = go(req, load().engine(host), planned, entry="cron", approved=False)
    require(req, len(host.spawns) <= 10, "an unanswered cron run whose planner returned 30 items spawned %d agents"
            % len(host.spawns))
    require(req, re.search(r"drop|cut|skip", run_text(env, summary), re.I),
            "the run does not log the agents it dropped past the guideline")


def check_req_020(load, env, monkeypatch) -> None:
    req = "REQ-020"
    plugin = load()
    for call in ("parallel", "pipeline"):
        host = FakeHost()
        source = fan(5000) if call == "parallel" else script(
            "const r = await pipeline(Array.from({length: 5000}, (_, i) => i), x => agent('p ' + x))\nreturn 1")
        summary = go(req, plugin.engine(host), source)
        require(req, summary.status == "failed" and not host.spawns,
                "%s() with 5000 items did not throw (%s, %d spawns)" % (call, summary.status, len(host.spawns)))
        require(req, "4096" in run_text(env, summary), "the %s() error does not name the 4096 cap" % call)


TOTAL = script("return {total: budget.total}")


def check_req_021(load, env, monkeypatch) -> None:
    req = "REQ-021"
    plugin = load()
    for budget, want in ((500000, 500000), (None, None)):
        summary = go(req, plugin.engine(FakeHost()), TOTAL, budget=budget)
        got = deep_find(result_json(env, summary), "total")
        require(req, got == [want], "budget.total is %r for budget %r" % (got, budget))
    FakeSubagents(env.root / "steps").install(monkeypatch)
    s = plugin.register()
    for session, message, want in (("d1", "use a workflow +500k", 500000), ("d2", "use a workflow", None)):
        before = set(env.runs.iterdir()) if env.runs.is_dir() else set()
        s.user_turn(message, session=session)
        s.ctx.call_tool("workflow", {"script": TOTAL}, session=session, user_task=message)
        new = [p for p in env.runs.iterdir() if p not in before and (p / "result.json").is_file()]
        got = [v for p in new for v in deep_find(json.loads((p / "result.json").read_text()), "total")]
        require(req, got == [want], "after %r budget.total is %r, not %r" % (message, got, want))


def check_req_022(load, env, monkeypatch) -> None:
    req = "REQ-022"
    plugin = load()
    asked = go(req, plugin.engine(FakeHost()), fan(30), approved=False)
    ran = go(req, plugin.engine(FakeHost()), fan(30), approved=True)
    require(req, re.search(r"large", asked.text + ran.text, re.I),
            "a 30-agent run shows no large-workflow warning")
    spent = {"fan-%d" % n: {"ok": True, "text": "ab"[n], "tokens": 800_000} for n in range(2)}
    rich = go(req, plugin.engine(FakeHost(answers=spent)), fan(2))
    require(req, re.search(r"large", rich.text, re.I), "a run that spent 1.6M tokens shows no large-workflow warning")
    small = go(req, plugin.engine(FakeHost()), fan(2))
    require(req, not re.search(r"large", small.text, re.I), "a two-agent run is called large")


def check_req_031(load, env, monkeypatch) -> None:
    req = "REQ-031"
    plugin = load()
    real_mono, real_time = time.monotonic, time.time
    m0, t0 = real_mono(), real_time()
    monkeypatch.setattr(time, "monotonic", lambda: m0 + (real_mono() - m0) * 2000)
    monkeypatch.setattr(time, "time", lambda: t0 + (real_time() - t0) * 2000)
    thread, box = in_thread(plugin.engine(FakeHost()).run, script("let n = 0\nwhile (true) { n++ }"),
                            args=None, budget_tokens=None, entry="user", approved=True)
    try:
        time.sleep(0.4)  # ~13 fake minutes: below the 30 min idle limit
        require(req, thread.is_alive() and runner_pids(), "an idle script was stopped long before 30 minutes")
        thread.join(20)
        require(req, not thread.is_alive(), "an idle script was not stopped within 20 s (~11 fake hours)")
        if "error" in box:
            raise box["error"]
        summary = box["value"]
        require(req, summary.status in ("stopped", "failed"), "an idle script ended %r" % summary.status)
        require(req, re.search(r"idle|30\s*min|without an agent|no agent call", summary.text, re.I),
                "the stop does not give the reason: %r" % summary.text[:300])
        require(req, wait_for(lambda: not runner_pids(), 5), "the idle runner process is still running")
    finally:
        reap_until_done(thread)
