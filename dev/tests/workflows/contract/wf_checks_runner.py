"""Checks of the runner, the vendored runtime and the engine API: REQ-001, 002, 003, 026, 032, 036."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from wf_contract_fakes import FakeHost
from wf_contract_harness import require
from wf_contract_run import deep_find, go, in_thread, result_json, runner_pids, script

FINDINGS = {"type": "object", "required": ["findings"], "properties": {"findings": {
    "type": "array", "items": {"type": "object", "required": ["title", "file"],
                               "properties": {"title": {"type": "string"}, "file": {"type": "string"}}}}}}
VERDICT = {"type": "object", "required": ["isReal"], "properties": {"isReal": {"type": "boolean"}}}
REVIEW = """export const meta = {
  name: 'review-changes',
  description: 'Review changed files across dimensions, verify each finding',
  phases: [{ title: 'Review' }, { title: 'Verify' }],
}
const FINDINGS_SCHEMA = %s
const VERDICT_SCHEMA = %s
const DIMENSIONS = [{key: 'bugs', prompt: 'find bugs'}, {key: 'perf', prompt: 'find slow code'}]
const results = await pipeline(
  DIMENSIONS,
  d => agent(d.prompt, {label: `review:${d.key}`, phase: 'Review', schema: FINDINGS_SCHEMA}),
  review => parallel(review.findings.map(f => () =>
    agent(`Adversarially verify: ${f.title}`, {label: `verify:${f.file}`, phase: 'Verify', schema: VERDICT_SCHEMA})
      .then(v => ({...f, verdict: v}))
  ))
)
const confirmed = results.flat().filter(Boolean).filter(f => f.verdict?.isReal)
return { confirmed }
""" % (json.dumps(FINDINGS), json.dumps(VERDICT))


def _ok(value) -> dict:
    return {"ok": True, "text": json.dumps(value)}


def check_req_001(load, env, monkeypatch) -> None:
    req = "REQ-001"
    host = FakeHost(answers={
        "review:bugs": _ok({"findings": [{"title": "t1", "file": "a.py"}]}),
        "review:perf": _ok({"findings": [{"title": "t2", "file": "b.py"}]}),
        "verify:a.py": _ok({"isReal": True}), "verify:b.py": _ok({"isReal": False})},
        scripts={"child": script("return {doubled: args.n * 2}", name="child")})
    engine = load().engine(host)
    summary = go(req, engine, REVIEW)
    require(req, summary.status == "done", "the canonical review-changes script ended %r: %s"
            % (summary.status, summary.text))
    require(req, sorted(host.labels()) == ["review:bugs", "review:perf", "verify:a.py", "verify:b.py"],
            "the canonical script spawned %s" % host.labels())
    require(req, all(r.get("schema") == FINDINGS for r in host.spawns if r["label"].startswith("review")),
            "agent({schema}) did not reach the host as the script's JSON Schema")
    confirmed = deep_find(result_json(env, summary), "confirmed")
    require(req, confirmed and [f.get("file") for f in confirmed[0]] == ["a.py"],
            "the pipeline/parallel/schema result differs from Claude Code: %r" % confirmed)
    body = """phase('One')
log('hello from the script')
const x = await agent(args.q, {label: 'first'})
const child = await workflow('child', {n: 2})
return {x, child, total: budget.total, spent: budget.spent()}"""
    host2 = FakeHost(scripts=host.scripts)
    summary = go(req, load().engine(host2), script(body, phases=("One",)), args={"q": "question-Q"})
    value = result_json(env, summary)
    require(req, summary.status == "done" and [r["prompt"] for r in host2.spawns][:1] == ["question-Q"],
            "args/agent did not run unchanged: %s" % summary.text)
    require(req, deep_find(value, "child") == [{"doubled": 4}], "workflow() did not run the nested "
            "saved workflow through loadWorkflow: %r" % deep_find(value, "child"))
    require(req, deep_find(value, "total") == [None] and isinstance((deep_find(value, "spent") or [None])[0],
            (int, float)), "budget.total/budget.spent() differ from the Workflow API")


SANDBOX = """const g = globalThis
const probe = ['process', 'fetch', 'req' + 'uire', 'module', 'Buffer'].map(n => n + '=' + typeof g[n]).join(';')
let codegen = 'allowed'
try { (function () {}).constructor('return 1')() } catch (e) { codegen = 'blocked' }
await agent(probe + ';codegen=' + codegen, {label: 'probe'})
return 'ok'"""
IMPORT_RE = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(?\s*|\brequire\s*\(\s*)['"]([^'"]+)['"]""")


def check_req_002(load, env, monkeypatch) -> None:
    req = "REQ-002"
    plugin = load()
    vendor = plugin.root / "vendor" / "pi-subagents"
    source = vendor / "SOURCE.md"
    require(req, source.is_file(), "workflows/vendor/pi-subagents/SOURCE.md is missing")
    text = source.read_text(encoding="utf-8")
    require(req, "0.23.0" in text, "SOURCE.md does not pin pi-subagents 0.23.0")
    for name in ("runtime.js", "worker-source.js"):
        path = vendor / name
        require(req, path.is_file(), "the vendored %s is missing" % name)
        require(req, hashlib.sha256(path.read_bytes()).hexdigest() in text,
                "SOURCE.md does not record the SHA-256 of %s" % name)
    for path in sorted(vendor.rglob("*.js")):
        bad = [m for m in IMPORT_RE.findall(path.read_text(encoding="utf-8"))
               if not m.startswith(("node:", "./", "../"))]
        require(req, not bad, "%s imports %s (only node: modules and siblings)" % (path.name, bad))
    main = plugin.root / "runner" / "main.mjs"
    require(req, main.is_file() and "vendor/pi-subagents/" in main.read_text(encoding="utf-8"),
            "runner/main.mjs does not run the vendored runtime")
    host = FakeHost()
    summary = go(req, plugin.engine(host), script(SANDBOX))
    prompts = [r["prompt"] for r in host.spawns]
    want = "process=undefined;fetch=undefined;require=undefined;module=undefined;Buffer=undefined;codegen=blocked"
    require(req, prompts == [want], "the script sandbox exposes %s (run %s)" % (prompts, summary.status))


REFUSED = [
    ("Date.now", "await agent('a')\nconst t = Date.now()\nreturn t", 3),
    ("Math.random", "const r = Math.random()\nawait agent('a')", 2),
    ("new Date()", "await agent('a')\nawait agent('b')\nconst d = new Date()", 4),
    ("require", "const fs = require('fs')\nawait agent('a')", 2),
    ("import", "await agent('a')\nconst m = await import('node:fs')", 3),
    ("eval", "await agent('a')\nconst v = eval('1 + 1')", 3),
    ("a parse error", "await agent('a')\nconst = 5", 3),
]


def _refusal(req: str, engine, source: str) -> str:
    try:
        summary = go(req, engine, source)
    except Exception as exc:  # noqa: BLE001 - an explicit refusal may be raised
        return str(exc)
    require(req, summary.status == "failed", "a refused script ended %r" % summary.status)
    return str(summary.text)


def check_req_003(load, env, monkeypatch) -> None:
    req = "REQ-003"
    plugin = load()
    for what, body, line in REFUSED:
        host = FakeHost()
        report = _refusal(req, plugin.engine(host), script(body))
        require(req, not host.spawns, "a script with %s spawned %d agent(s) before the refusal"
                % (what, len(host.spawns)))
        require(req, re.search(r"line\D{0,3}%d\b" % line, report, re.I),
                "the refusal of %s does not report line %d: %r" % (what, line, report[:300]))
    host = FakeHost()
    _refusal(req, plugin.engine(host), "await agent('a')\nreturn 1\n")
    require(req, not host.spawns, "a script without a meta block spawned agents")
    host = FakeHost()
    summary = go(req, plugin.engine(host), script("const d = new Date(0)\nawait agent('a')\nreturn 1"))
    require(req, summary.status == "done" and len(host.spawns) == 1,
            "a deterministic script with new Date(0) was refused: %s" % summary.text)


OPTIONS = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}


def check_req_026(load, env, monkeypatch) -> None:
    req = "REQ-026"
    host = FakeHost()
    body = """const first = await agent('all options', {label: 'L1', phase: 'P', schema: %s,
  model: 'codex:gpt-5.6-sol', effort: 'high', isolation: 'worktree', agentType: 'mb-reviewer', gate: 'true'})
const again = await agent('continue please', {resume: 'L1'})
return {first, again}""" % json.dumps(OPTIONS)
    summary = go(req, load().engine(host), script(body, phases=("P",)))
    require(req, summary.status == "done", "a script using every agent option ended %r: %s"
            % (summary.status, summary.text))
    spawn = next((r for r in host.spawns if r.get("label") == "L1"), None)
    require(req, spawn, "the agent labelled L1 never reached the host")
    for key, want in (("model", "codex:gpt-5.6-sol"), ("effort", "high"), ("agentType", "mb-reviewer"),
                      ("isolation", "worktree"), ("schema", OPTIONS)):
        require(req, spawn.get(key) == want, "option %s reached the host as %r" % (key, spawn.get(key)))
    require(req, spawn.get("gate") == "true" or "true" in [c for c, _ in host.gates],
            "the gate option was dropped")
    require(req, [p for _, p in host.resumes if "continue please" in p],
            "agent({resume}) did not continue the earlier child")
    require(req, deep_find(result_json(env, summary), "first") not in ([], [None]),
            "the schema agent with every option returned null")


def _stdio_kinds(pid: int) -> set:
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    out = subprocess.run([lsof, "-a", "-p", str(pid), "-d", "0,1", "-F", "t"],
                         capture_output=True, text=True).stdout
    return {line[1:] for line in out.splitlines() if line.startswith("t")}


def check_req_032(load, env, monkeypatch) -> None:
    req = "REQ-032"
    state: dict = {}
    first_in, release = threading.Event(), threading.Event()

    def on_spawn(r: dict) -> None:
        if r.get("label") == "a1":
            state["a"] = set(runner_pids())
            first_in.set()
            release.wait(4)
        elif r.get("label") == "b1":
            state["both"] = set(runner_pids())
            state["kinds"] = {pid: _stdio_kinds(pid) for pid in state["both"]}
            for pid in state.get("a", ()):
                os.kill(pid, signal.SIGKILL)
            time.sleep(0.3)
            release.set()

    engine = load().engine(FakeHost(on_spawn=on_spawn))
    run_a = in_thread(go, req, engine, script("await agent('x', {label: 'a1'})\nawait agent('y', {label: 'a2'})"))
    first_in.wait(15)
    require(req, len(state.get("a", ())) == 1, "a run is not one runner/main.mjs process: %s" % state.get("a"))
    run_b = in_thread(go, req, engine, script("await agent('x', {label: 'b1'})\nawait agent('y', {label: 'b2'})"))
    for thread, _ in (run_a, run_b):
        thread.join(60)
    require(req, len(state.get("both", ())) == 2,
            "two concurrent runs ran in %d runner process(es)" % len(state.get("both", ())))
    require(req, all(k and k <= {"PIPE", "FIFO"} for k in state["kinds"].values()),
            "the runner does not talk over stdio pipes: %s" % state["kinds"])
    b = run_b[1].get("value")
    require(req, b is not None and b.status == "done", "the crash of one runner stopped the other run")
    require(req, "value" in run_a[1], "the run whose runner was killed never ended: %r" % run_a[1].get("error"))
    require(req, not (state["a"] & set(runner_pids())), "the killed runner is still alive")
    a = run_a[1].get("value")
    require(req, a.status != "done", "a run whose runner was killed reports done")


def check_req_036(load, env, monkeypatch) -> None:
    req = "REQ-036"
    engine = load().engine(FakeHost())
    for name in ("available", "run", "resume"):
        require(req, callable(getattr(engine, name, None)), "WorkflowEngine has no %s()" % name)
    require(req, engine.available() is True, "available() is %r with node installed" % engine.available())
    summary = go(req, engine, script("return await agent('one')"))
    for field in ("run_id", "status", "text", "result_path", "journal_path"):
        require(req, hasattr(summary, field), "RunSummary has no %s" % field)
    require(req, summary.status == "done" and Path(summary.result_path).is_file()
            and Path(summary.journal_path).is_file(), "run() did not return a finished RunSummary")
    thread, box = in_thread(engine.resume, summary.run_id)
    thread.join(60)
    again = box.get("value")
    require(req, again is not None and again.run_id == summary.run_id and again.status == "done",
            "resume(run_id) did not resume the run: %r" % (box.get("error") or again))
