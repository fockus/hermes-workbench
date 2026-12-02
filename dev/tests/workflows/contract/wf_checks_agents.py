"""Checks of the Hermes agent host (agents through hermes-subagents): REQ-007, 008, 009, 027, 028, 029, 030."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from wf_contract_fakes import FakeSubagents, fake_harnessrunner
from wf_contract_harness import Env, require
from wf_contract_run import deep_find, go, result_json, run_text, script, strings


def _hermes(load, env: Env, monkeypatch, behave=None):
    api = FakeSubagents(env.root / "steps", behave).install(monkeypatch)
    return api, load().engine(None)


def check_req_007(load, env, monkeypatch) -> None:
    req = "REQ-007"
    api, engine = _hermes(load, env, monkeypatch)
    body = """const r = await agent('review the diff', {label: 'rev', model: 'opus', effort: 'high', agentType: 'mb-reviewer'})
const p = await agent('plain step', {label: 'plain'})
return {r, p}"""
    summary = go(req, engine, script(body))
    rev = api.with_prompt("review the diff")
    require(req, rev, "the agent call did not run as a Hermes child through the hermes-subagents API")
    call = rev[0]
    require(req, call["agent_type"] == "mb-reviewer", "agentType reached the API as %r" % call["agent_type"])
    require(req, (call.get("model"), call.get("effort")) == ("opus", "high"),
            "model/effort reached the API as %r/%r" % (call.get("model"), call.get("effort")))
    require(req, api.with_prompt("plain step") and summary.status == "done",
            "an agent without options did not run through the API: %s" % summary.text)


def check_req_008(load, env, monkeypatch) -> None:
    req = "REQ-008"
    calls = fake_harnessrunner(monkeypatch)
    step_spec = sys.modules["harnessrunner"].StepSpec
    api, engine = _hermes(load, env, monkeypatch)
    for prefix in ("codex", "pi", "claude-code"):
        start = len(calls)
        summary = go(req, engine, script("return await agent('port the parser', {label: 'port', model: '%s:m1'})"
                                         % prefix))
        steps = [s for name, a, kw in calls[start:] if name == "run_step"
                 for s in (*a, *kw.values()) if isinstance(s, step_spec)]
        require(req, any(s.harness == prefix and s.model == "m1" and "port the parser" in s.prompt for s in steps),
                "the %s:m1 agent did not run as harness-runner run_step(StepSpec(harness=%r, model='m1'))"
                % (prefix, prefix))
        require(req, "harness ok" in strings(result_json(env, summary)),
                "the %s agent's harness reply is not its value" % prefix)
    require(req, not api.with_prompt("port the parser"), "a harness-prefixed agent also ran as a Hermes child")


def check_req_009(load, env, monkeypatch) -> None:
    req = "REQ-009"
    monkeypatch.setitem(sys.modules, "harnessrunner", None)
    api, engine = _hermes(load, env, monkeypatch)
    body = """const a = await agent('port the parser', {label: 'codex-step', model: 'codex:gpt-5.6-sol'})
const b = await agent('sibling step', {label: 'sib'})
return {harness_null: a === null, sibling: b}"""
    summary = go(req, engine, script(body))
    require(req, not api.with_prompt("port the parser"),
            "a harness-prefixed model ran as a Hermes child without harness-runner")
    require(req, deep_find(result_json(env, summary), "harness_null") == [True],
            "the agent the host cannot honour did not fail")
    require(req, re.search(r"harness.?runner", run_text(env, summary), re.I),
            "the failure does not say harness-runner is missing")
    require(req, api.with_prompt("sibling step"), "the sibling agent did not continue")


def _git(cwd: Path, *argv: str) -> str:
    return subprocess.run(["git", *argv], cwd=cwd, capture_output=True, text=True, check=True).stdout


def _worktrees(repo: Path) -> list[Path]:
    rows = _git(repo, "worktree", "list", "--porcelain").splitlines()
    return [Path(r[9:]).resolve() for r in rows if r.startswith("worktree ")
            and Path(r[9:]).resolve() != repo.resolve()]


def check_req_027(load, env, monkeypatch) -> None:
    req = "REQ-027"
    repo = env.project
    _git(repo, "-c", "init.defaultBranch=main", "init", "-q")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    (repo / "README").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "README")
    _git(repo, "commit", "-qm", "base")
    seen: dict = {}

    def behave(prompt: str, kw: dict):
        seen[prompt] = Path(kw["cwd"]).resolve()
        if "EDIT" in prompt:
            (Path(kw["cwd"]) / "edited.txt").write_text("changed\n", encoding="utf-8")
        return "done", "finished"

    api, engine = _hermes(load, env, monkeypatch, behave)
    body = """const e = await agent('EDIT the file', {label: 'editor', isolation: 'worktree'})
const n = await agent('look only', {label: 'reader', isolation: 'worktree'})
return {e, n}"""
    summary = go(req, engine, script(body))
    require(req, all(seen.get(p) not in (None, repo.resolve()) for p in ("EDIT the file", "look only")),
            "an isolated agent ran in the main checkout, not in a worktree: %s" % seen)
    require(req, not _git(repo, "status", "--porcelain").strip(), "the isolated agent changed the main tree")
    branches = [b for b in _git(repo, "branch", "--format=%(refname:short)").split() if b != "main"]
    kept = [b for b in branches if "edited.txt" in _git(repo, "diff", "--name-only", "main", b)]
    require(req, kept, "the worktree change is not kept on a branch (branches %s)" % branches)
    require(req, _git(repo, "show", "%s:edited.txt" % kept[0]) == "changed\n",
            "the branch %s does not hold the agent's edit" % kept[0])
    require(req, kept[0] in run_text(env, summary), "the run does not report the branch %s" % kept[0])
    left = [t for t in _worktrees(repo) if not (t / "edited.txt").exists()]
    require(req, not left, "the unchanged worktree was not removed: %s" % left)


def check_req_028(load, env, monkeypatch) -> None:
    req = "REQ-028"
    api, engine = _hermes(load, env, monkeypatch)
    body = """const bad = await agent('fix it', {label: 'gated', gate: "sh -c 'echo GATE-OUT-42; exit 3'"})
const good = await agent('fix it too', {label: 'fine', gate: 'true'})
return {gated_null: bad === null, fine: good}"""
    summary = go(req, engine, script(body))
    value = result_json(env, summary)
    require(req, deep_find(value, "gated_null") == [True], "an agent whose gate exited 3 did not fail")
    require(req, "GATE-OUT-42" in run_text(env, summary), "the gate output is not the agent's error")
    require(req, deep_find(value, "fine") not in ([], [None]), "an agent whose gate passed failed")


def check_req_029(load, env, monkeypatch) -> None:
    req = "REQ-029"

    def behave(prompt: str, kw: dict):
        if "CRASH-STEP" in prompt:
            raise RuntimeError("provider down")
        return ("failed", "it broke") if "FAIL-STEP" in prompt else ("done", "fine")

    api, engine = _hermes(load, env, monkeypatch, behave)
    body = """const r = await parallel([
  () => agent('step one', {label: 'one'}),
  () => agent('FAIL-STEP', {label: 'two'}),
  () => agent('CRASH-STEP', {label: 'three'}),
  () => agent('step four', {label: 'four'}),
])
const after = await agent('after the failures', {label: 'after'})
return {marks: r.map(x => x === null ? 'NULL' : 'OK'), after}"""
    summary = go(req, engine, script(body))
    value = result_json(env, summary)
    require(req, deep_find(value, "marks") == [["OK", "NULL", "NULL", "OK"]],
            "failed agents did not return null beside their siblings: %r (%s)"
            % (deep_find(value, "marks"), summary.status))
    require(req, api.with_prompt("after the failures"), "the run stopped after a failed agent")


VERDICT = {"type": "object", "required": ["verdict"],
           "properties": {"verdict": {"type": "string", "enum": ["pass", "fail"]}}}


def check_req_030(load, env, monkeypatch) -> None:
    req = "REQ-030"
    tries: dict = {}

    def behave(prompt: str, kw: dict):
        key = "fix" if "SCHEMA-FIX" in prompt else "never" if "SCHEMA-NEVER" in prompt else "other"
        tries[key] = tries.get(key, 0) + 1
        if key == "fix":
            return "done", json.dumps({"verdict": "unknown" if tries[key] == 1 else "pass"})
        if key == "never" and tries[key] == 3:
            return "done", json.dumps({"verdict": "unknown"})
        return "done", "this is not the object you asked for"

    api, engine = _hermes(load, env, monkeypatch, behave)
    body = """const fixed = await agent('SCHEMA-FIX judge', {label: 'fix', schema: %s})
const never = await agent('SCHEMA-NEVER judge', {label: 'never', schema: %s})
return {fixed, never_null: never === null}""" % (json.dumps(VERDICT), json.dumps(VERDICT))
    summary = go(req, engine, script(body))
    value = result_json(env, summary)
    require(req, deep_find(value, "fixed") == [{"verdict": "pass"}] and tries.get("fix") == 2,
            "the schema agent was not retried to a valid object (%s tries, %r)"
            % (tries.get("fix"), deep_find(value, "fixed")))
    require(req, tries.get("never") == 3, "an always-invalid answer was tried %s times, not 1 + 2 retries"
            % tries.get("never"))
    require(req, deep_find(value, "never_null") == [True], "an always-invalid answer did not return null")
    require(req, re.search(r"schema", run_text(env, summary).replace(json.dumps(VERDICT), ""), re.I),
            "the null schema result carries no reason")
