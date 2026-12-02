"""Checks of how runs start and what ships: REQ-004, 005, 006, 010, 011, 012, 016."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

from wf_contract_fakes import FakeHost, FakeSubagents, enums, has_numeric
from wf_contract_harness import Env, require
from wf_contract_run import go, result_json, script, strings

ESTIMATE = re.compile(r"\d[\d,.]*\s*[kKmM]?\s*tokens?\b", re.I)
SMALL = script("await agent('opt-in step', {label: 'one'})\nreturn 'ok'")
TEMPLATES = ("chain", "route", "parallel", "orchestrate", "evaluate", "adversarial-verify", "judge-panel",
             "loop-until-dry")


def _runs(env: Env) -> list[Path]:
    return sorted(p for p in env.runs.iterdir() if p.is_dir()) if env.runs.is_dir() else []


def _saved(folder: Path, name: str, marker: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / ("%s.js" % name)
    path.write_text(script("await agent('%s', {label: 'saved'})\nreturn '%s'" % (marker, marker), name=name),
                    encoding="utf-8")
    return path


def check_req_004(load, env, monkeypatch) -> None:
    req = "REQ-004"
    FakeSubagents(env.root / "steps").install(monkeypatch)
    s = load().register()
    tool = s.ctx.tools.get("workflow")
    require(req, tool, "no `workflow` tool is registered")
    check = getattr(tool, "check_fn", None)
    require(req, check is None or check(), "the workflow tool is not available in every session")
    text = " ".join([str((tool.schema or {}).get("description", "")), str(getattr(tool, "description", ""))])
    for needle, what in (("explicit", "an explicit user request"), ("workflow", "the word workflow"),
                         ("command", "a saved workflow command"), ("cli", "the CLI"), ("cron", "a cron job"),
                         ("ultracode", "ultracode")):
        require(req, needle in text.lower(), "the tool description does not permit runs from %s" % what)


def check_req_005(load, env, monkeypatch) -> None:
    req = "REQ-005"
    api = FakeSubagents(env.root / "steps").install(monkeypatch)
    s = load().register()
    s.user_turn("what is the capital of France?", session="plain")
    out = s.ctx.call_tool("workflow", {"script": SMALL}, session="plain", user_task="what is the capital?")
    require(req, not api.calls and not _runs(env), "a model-initiated run without opt-in started")
    require(req, "\n" not in out.strip() and ESTIMATE.search(out),
            "the refusal is not a one-line proposal with a cost estimate: %r" % out[:300])
    s.user_turn("use a workflow to review this", session="asked")
    s.ctx.call_tool("workflow", {"script": SMALL}, session="asked", user_task="use a workflow")
    require(req, api.with_prompt("opt-in step"), "a run the user asked for was refused")
    api.calls.clear()
    s.user_turn("thanks, what time is it?", session="asked")
    out = s.ctx.call_tool("workflow", {"script": SMALL}, session="asked", user_task="what time is it?")
    require(req, not api.calls, "the opt-in of an earlier turn started a run on a later ordinary turn")
    require(req, "\n" not in out.strip() and ESTIMATE.search(out),
            "the later-turn refusal is not a one-line proposal with a cost estimate: %r" % out[:300])
    s.ctx.cron = SimpleNamespace(job_id="nightly", name="nightly")
    s.ctx.call_tool("workflow", {"script": SMALL}, session="cron-1", user_task="")
    require(req, api.with_prompt("opt-in step"), "a run started by a cron job was refused")


def check_req_006(load, env, monkeypatch) -> None:
    req = "REQ-006"
    api = FakeSubagents(env.root / "steps").install(monkeypatch)
    _saved(env.project / ".claude" / "workflows", "review-changes", "from-project-claude")
    _saved(env.hermes_home / "workflows", "nightly-audit", "from-hermes-home")
    s = load().register()
    for name in ("review-changes", "nightly-audit"):
        require(req, name in s.ctx.commands, "the saved workflow %s has no /%s command" % (name, name))
    s.command(req, "review-changes")
    require(req, api.with_prompt("from-project-claude"), "/review-changes did not run the saved workflow")


def check_req_010(load, env, monkeypatch) -> None:
    req = "REQ-010"
    root = load().root
    for name in TEMPLATES:
        path = root / "templates" / ("%s.js" % name)
        require(req, path.is_file(), "the saved workflow template %s is missing" % name)
        text = path.read_text(encoding="utf-8")
        require(req, text.lstrip().startswith("export const meta") and "whenToUse" in text,
                "template %s has no meta block with whenToUse" % name)
    skill = root / "skills" / "workflow-patterns" / "SKILL.md"
    require(req, skill.is_file(), "the workflow-patterns skill is missing")
    body = skill.read_text(encoding="utf-8").lower()
    require(req, "single agent" in body or "single-agent" in body,
            "the workflow-patterns decision tree does not start from a single agent")
    for name in TEMPLATES[:5]:
        require(req, name in body, "the decision tree does not name the %s pattern" % name)


def check_req_011(load, env, monkeypatch) -> None:
    req = "REQ-011"
    plugin = load()
    host = FakeHost()
    go(req, plugin.engine(host), "route", args={"task": "translate this document well"})
    offered = [e for r in host.spawns for e in enums(r.get("schema"))]
    require(req, any(re.search(r"single", str(e), re.I) for e in offered),
            "the route workflow does not offer a single-agent route: %s" % offered)
    for args in ({"task": "t"}, {"task": "t", "max_iterations": 3}, {"task": "t", "threshold": 0.9}):
        host = FakeHost()
        try:
            summary = go(req, plugin.engine(host), "evaluate", args=args)
            ended = summary.status
        except AssertionError:
            raise
        except Exception:  # noqa: BLE001 - refusing to start may raise
            ended = "failed"
        require(req, not host.spawns and ended != "done", "evaluate started with args %s" % args)
    host = FakeHost(scores=[0.5, 0.7, 0.6, 0.6] + [0.6] * 9)
    summary = go(req, plugin.engine(host), "evaluate",
                 args={"task": "write a haiku", "max_iterations": 8, "threshold": 0.9})
    scored = [k for k, r in enumerate(host.spawns, 1) if has_numeric(r.get("schema"))]
    require(req, len(scored) == 4, "evaluate scored %d rounds; two rounds without improvement after the "
            "best must stop it at 4" % len(scored))
    for scores, threshold, rounds, want in (([0.5, 0.95], 0.9, 8, 2), ([0.1, 0.2, 0.3, 0.4, 0.5], 0.99, 3, 3)):
        short = FakeHost(scores=scores)
        go(req, plugin.engine(short), "evaluate",
           args={"task": "write a haiku", "max_iterations": rounds, "threshold": threshold})
        got = sum(1 for r in short.spawns if has_numeric(r.get("schema")))
        require(req, got == want, "evaluate with scores %s, threshold %s and max_iterations %d scored %d rounds, "
                "not %d" % (scores, threshold, rounds, got, want))
    best = {"DRAFT-%d" % (scored[1] - 1)}
    found = " ".join(strings(result_json(env, summary)))
    require(req, any(b in found for b in best), "evaluate did not return the best draft (%s)" % best)


def check_req_012(load, env, monkeypatch) -> None:
    req = "REQ-012"
    FakeSubagents(env.root / "steps").install(monkeypatch)
    s = load().register()
    s.user_turn("use a workflow to translate this document well")
    s.ctx.call_tool("workflow", {"task": "translate this document well"},
                    user_task="use a workflow to translate this document well")
    executed = [p.read_text(encoding="utf-8") for run in _runs(env) for p in run.glob("script*")]
    require(req, any(re.search(r"name['\"]?\s*:\s*['\"]route['\"]", text) for text in executed),
            "a workflow request without a pattern did not run the route workflow")


def check_req_016(load, env, monkeypatch) -> None:
    req = "REQ-016"
    plugin = load()
    places = [(env.project / ".hermes" / "workflows", "from:project-hermes"),
              (env.project / ".agents" / "workflows", "from:project-agents"),
              (env.project / ".claude" / "workflows", "from:project-claude"),
              (env.hermes_home / "workflows", "from:hermes-home"),
              (env.home / ".claude" / "workflows", "from:home-claude")]
    files = [_saved(folder, "pick", marker) for folder, marker in places]
    for path, (_, marker) in zip(files, places):
        host = FakeHost()
        go(req, plugin.engine(host), "pick", entry="cli")
        got = [r["prompt"] for r in host.spawns]
        require(req, got == [marker], "with copies down to %s the saved workflow ran %s" % (marker, got))
        path.unlink()
