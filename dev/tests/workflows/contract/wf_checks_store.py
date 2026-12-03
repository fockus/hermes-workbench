"""Checks of the run store, resume, the summary, the diagram and the kanban record:
REQ-013, 014, 015, 024, 035, 037."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import stat
import threading
import time
from pathlib import Path

from wf_contract_fakes import FakeHost, FakeSubagents
from wf_contract_harness import require
from wf_contract_run import go, in_thread, result_json, run_dir, script, strings, wait_for

DAY = 86400
SIX = [("s%d" % n, "prompt %d" % n) for n in range(1, 7)]


def _six(edit: int | None = None) -> str:
    lines = ["r.push(await agent('%s%s', {label: '%s'}))" % (p, "-edited" if n == edit else "", lbl)
             for n, (lbl, p) in enumerate(SIX, 1)]
    return script("const r = []\n" + "\n".join(lines) + "\nreturn r", name="six")


def _holds(value, target) -> bool:
    """``target`` is ``value`` or a value nested anywhere in it."""
    if value == target:
        return True
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return any(_holds(v, target) for v in items)


def _age(path: Path, days: float) -> None:
    stamp = time.time() - days * DAY
    for p in [*path.rglob("*"), path]:
        os.utime(p, (stamp, stamp))


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def check_req_013(load, env, monkeypatch) -> None:
    req = "REQ-013"
    engine = load().engine(FakeHost())
    old, recent = (run_dir(env, go(req, engine, script("return %d" % n))) for n in (1, 2))
    _age(old, 15)
    _age(recent, 13)
    source = script("return await agent('stored')")
    summary = go(req, engine, source)
    folder = run_dir(env, summary)
    require(req, folder.is_dir() and folder.parent == env.runs,
            "the run is not stored in $HERMES_HOME/workflows/runs/<run>")
    names = sorted(p.name for p in folder.iterdir())
    require(req, "journal.jsonl" in names and "result.json" in names and any(n.startswith("script") for n in names),
            "the run folder lacks the script, the journal or the result: %s" % names)
    require(req, any(p.read_text(encoding="utf-8") == source for p in folder.glob("script*") if p.is_file()),
            "no script* file of the run folder holds the executed source")
    for path in [env.runs, folder, *[p for p in folder.rglob("*") if p.is_dir()]]:
        require(req, _mode(path) == 0o700, "%s is %o, not 0700" % (path.name, _mode(path)))
    for path in [p for p in folder.rglob("*") if p.is_file()]:
        require(req, _mode(path) == 0o600, "%s is %o, not 0600" % (path.name, _mode(path)))
    require(req, not old.exists(), "a run older than 14 days was kept")
    require(req, recent.exists(), "a run younger than 14 days was removed")


def check_req_014(load, env, monkeypatch) -> None:
    req = "REQ-014"
    plugin = load()
    first = FakeHost(answers={lbl: {"ok": True, "text": "first-" + lbl} for lbl, _ in SIX})
    summary = go(req, plugin.engine(first), _six())
    require(req, len(first.spawns) == 6, "the first run spawned %d agents" % len(first.spawns))
    later = FakeHost(answers={lbl: {"ok": True, "text": "later-" + lbl} for lbl, _ in SIX})
    thread, box = in_thread(plugin.engine(later).resume, summary.run_id, script=_six(edit=4))
    thread.join(60)
    require(req, "value" in box, "resume(run_id, script) failed: %r" % box.get("error"))
    got = [r["prompt"] for r in later.spawns]
    require(req, got == ["prompt 4-edited", "prompt 5", "prompt 6"],
            "resume with the fourth prompt edited ran %s live instead of agents 4-6" % got)
    want = ["first-s1", "first-s2", "first-s3", "later-s4", "later-s5", "later-s6"]
    resumed = box["value"]
    require(req, resumed.status == "done" and _holds(result_json(env, resumed), want),
            "the resumed run did not return the cached values of agents 1-3 and the live ones of 4-6: %s %r"
            % (resumed.status, result_json(env, resumed)))


def _first_three(path: Path) -> str:
    """The journal text once it holds entries for agents 0-2, else ""."""
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    entries = []
    for line in text.splitlines():
        with contextlib.suppress(ValueError):
            entries.append(json.loads(line))
    indices = {e.get("index") for e in entries if isinstance(e, dict) and isinstance(e.get("index"), int)}
    return text if {0, 1, 2} <= indices else ""


def check_req_015(load, env, monkeypatch) -> None:
    req = "REQ-015"
    hold = threading.Event()

    def behave(prompt: str, kw: dict):
        if prompt == "prompt 4":
            hold.wait(30)
        return "done", "ok"

    api = FakeSubagents(env.root / "steps", behave).install(monkeypatch)
    thread, box = in_thread(load().engine(None).run, _six(), args=None, budget_tokens=None, entry="user",
                            approved=True)
    require(req, wait_for(lambda: api.with_prompt("prompt 4"), 30), "the run never reached its fourth agent")
    folders = [p for p in env.runs.iterdir() if p.is_dir()] if env.runs.is_dir() else []
    written = wait_for(lambda: len(folders) == 1 and _first_three(folders[0] / "journal.jsonl"), 5)
    hold.set()
    thread.join(30)
    require(req, len(folders) == 1, "the held run has no single run folder: %s" % folders)
    require(req, written, "journal.jsonl did not hold agents 1-3 while agent 4 was still running")
    folder = folders[0]
    (folder / "journal.jsonl").write_text(written, encoding="utf-8")  # the journal at the crash
    (folder / "result.json").unlink(missing_ok=True)
    api.calls.clear()
    s = load().register()
    s.fire("on_session_start", session_id="restart", model="m", platform="cli")
    require(req, wait_for(lambda: (folder / "result.json").is_file(), 30),
            "Hermes started and did not resume the unfinished run")
    got = api.prompts()
    require(req, got == ["prompt 4", "prompt 5", "prompt 6"],
            "the resumed run spawned %s instead of the three unfinished agents" % got)


def check_req_024(load, env, monkeypatch) -> None:
    req = "REQ-024"
    import hermes_cli.kanban_db as kb

    labels = ("k-one", "k-two", "k-three")
    body = "\n".join("await agent('task %s', {label: '%s'})" % (n, n) for n in labels)
    go(req, load().engine(FakeHost()), script(body + "\nreturn 'k'"))
    require(req, kb.board_exists("workflows"), "there is no kanban board `workflows`")
    path = kb.kanban_db_path(board="workflows")
    require(req, path.is_file(), "the kanban board `workflows` has no database")
    with contextlib.closing(sqlite3.connect("file:%s?mode=ro" % path, uri=True)) as conn:
        rows = [str(title) for (title,) in conn.execute("SELECT title FROM tasks")]
    missing = [n for n in labels
               if not any(n in row and not any(m in row for m in labels if m != n) for row in rows)]
    require(req, not missing, "agents %s are not tasks on the board workflows" % missing)


SECRET = "sk-ant-api03-" + "A" * 40


def check_req_035(load, env, monkeypatch) -> None:
    req = "REQ-035"
    body = """const a = await agent('one', {label: 'one'})
return {blob: 'x'.repeat(60000), key: 'sk-ant-api03-' + 'A'.repeat(40), a}"""
    summary = go(req, load().engine(FakeHost()), script(body))
    text = str(summary.text)
    require(req, len(text) <= 5000, "the summary is %d characters, above ~1000 tokens" % len(text))
    require(req, str(summary.run_id) in text, "the summary does not carry the run id")
    require(req, summary.result_path and str(summary.result_path) in text,
            "the summary does not carry the result path")
    require(req, summary.journal_path and str(summary.journal_path) in text,
            "the summary does not carry the journal path")
    require(req, SECRET not in text, "the summary leaks a secret from the result")
    short = go(req, load().engine(FakeHost()), script("return {key: 'sk-ant-api03-' + 'A'.repeat(40), a: 1}"))
    require(req, SECRET not in str(short.text), "the summary leaks a secret from a short result")


def _diagram(value) -> str | None:
    for text in strings(value):
        body = text.strip().removeprefix("```mermaid").removesuffix("```").strip()
        if body.startswith(("flowchart", "graph")):
            return body
    return None


def check_req_037(load, env, monkeypatch) -> None:
    req = "REQ-037"
    FakeSubagents(env.root / "steps").install(monkeypatch)
    plugin = load()
    host = FakeHost(answers={"build-c": {"ok": False, "error": "boom"}})
    body = """phase('Plan')
await agent('plan it', {label: 'plan-a'})
phase('Build')
const r = await parallel([() => agent('build b', {label: 'build-b'}), () => agent('build c', {label: 'build-c'})])
return r"""
    summary = go(req, plugin.engine(host), script(body, phases=("Plan", "Build")))
    diagram = _diagram(result_json(env, summary))
    require(req, diagram, "result.json carries no Mermaid diagram")
    for needle in ("Plan", "Build", "plan-a", "build-b", "build-c"):
        require(req, needle in diagram, "the diagram does not show %s" % needle)
    require(req, any("build-c" in line and "null" in line.lower() for line in diagram.splitlines()),
            "the diagram does not mark the failed agent null")
    shown = plugin.register().command(req, "workflow", "show %s" % summary.run_id)
    lines = [line.strip() for line in diagram.splitlines() if line.strip()]
    require(req, all(line in shown for line in lines), "/workflow show does not carry the run's diagram")
