"""Phase 2 integration (Task 18): scenarios 1, 2 and 4 of requirements.md in full, and the Pi and uc legs HR2 added
to scenarios 3, 5, 7 and 8, over the real wiring — `harnessrunner.register(ctx)`, the package's Runner as each
consumer imports it, the harness_* tools and `hermes harness doctor` — with Claude Code, Codex and Pi faked at the
process boundary only (fake CLIs replaying the recorded streams) and the kanban board in the temporary HERMES_HOME."""

import dataclasses
import json
import time
from pathlib import Path

from hr_fakes import alive
from hr_it_plugin import DEEPSEEK, PI_DEEPSEEK, Hermes, Plugin, layer, ledger, uc_comments, user_layer
from hr_steps import Background, git, git_tree, kanban_task, make_spec, opt, secret_stream, wait_for
from subagents.api_step import runner_class

import harnessrunner
import harnessrunner.api
from harnessrunner.process import EXIT_TIMEOUT
from harnessrunner.store import SessionStore

VERDICT = {"type": "object", "properties": {"verdict": {"type": "string"}}, "required": ["verdict"],
           "additionalProperties": False}
WITH_SUMMARY = {**VERDICT, "properties": {**VERDICT["properties"], "summary": {"type": "string"}},
                "required": ["verdict", "summary"]}
NOTE = "also run the linter"
KEYS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY")
SECRET = "sk-ant-api03-PHASETWOSECRETPHASETWOSECRET00000"


def pi_spec(tmp_path: Path, **overrides):
    return make_spec(tmp_path, **{"harness": "pi", "model": DEEPSEEK, **overrides})


def stdin_messages(fake_bin, name: str) -> list[tuple[float, str]]:
    return [(r["t"], r["stdin"]) for r in fake_bin.stdin(name)]


def test_REQ_001__one_contract_across_three_harnesses(tmp_path, fake_bin):
    fake_bin.install("claude")
    fake_bin.install("codex", runs=[{"hang": 120}, {}])
    fake_bin.install("pi", runs=[{"hang": 60, "spawn_child": True}])
    user_layer("pi", PI_DEEPSEEK)
    plugin = Plugin()
    review = make_spec(tmp_path, task_id="t-claude", role="reviewer", prompt="Review the diff")
    ultracode, workflow, subagents = harnessrunner.Runner(), harnessrunner.api.Runner(), runner_class(harnessrunner)()

    first = ultracode.run_step(review)
    fix = ultracode.run_step(dataclasses.replace(review, prompt="Fix the finding", session_id=first.session_id))
    hermes = Hermes(tmp_path, task_id="t-codex", role="reviewer", harness="codex", prompt="Review the diff")
    try:
        sid = wait_for(lambda: fake_bin.runs("codex") and (rec := SessionStore().load("t-codex") or {}).get("started")
                       and rec.get("session_id"), 30)
        assert sid
        hermes.crash()  # Hermes restarts during the Codex step
        codex = workflow.resume("t-codex")
    finally:
        hermes.crash()
    pi_step = Background(subagents.run_step, dataclasses.replace(review, task_id="t-pi", harness="pi", model=DEEPSEEK))
    assert wait_for(lambda: fake_bin.runs("pi"), 30)
    started = time.time()
    plugin.tool("harness_stop", task_id="t-pi")
    pi = pi_step.join(15)

    results = (first, fix, codex, pi)
    assert all(type(r) is harnessrunner.StepResult for r in results)
    assert [r.harness for r in results] == ["claude-code", "claude-code", "codex", "pi"]
    assert (first.exit_status, fix.exit_status, codex.exit_status) == (0, 0, 0) and pi.exit_status != 0
    assert opt(fake_bin.runs("claude")[1]["argv"], "--resume") == first.session_id == fix.session_id
    orphan, resumed = fake_bin.runs("codex")
    assert resumed["argv"][:3] == ["exec", "resume", sid] and codex.session_id == sid
    [pi_run] = fake_bin.runs("pi")
    assert time.time() - started <= 10  # no orphan left within the same 10 s of stop
    assert wait_for(lambda: not alive(pi_run["pid"]) and not alive(pi_run["child_pid"]), started + 10 - time.time()) \
        and time.time() - started <= 10
    assert wait_for(lambda: not alive(orphan["pid"]), 10)
    assert plugin.states() == {"t-claude": "done", "t-codex": "done", "t-pi": "stopped"}


def test_REQ_003__steering_idle_timeout_tools_and_the_uc_bridge(tmp_path, fake_bin):
    fake_bin.install("claude", runs=[{"stream": "steered", "hang": 10, "actions": [["uc", "ask", "which branch?"]]},
                                     {"silent": 60}])
    fake_bin.install("pi", runs=[{"hang": 10, "actions": [["uc", "note", "tests pass"],
                                                          ["uc", "fail", "the build is broken"]]}])
    fake_bin.install("codex", runs=[{"hang": 5}, {"stream": "resume_steer"}])
    user_layer("pi", PI_DEEPSEEK)
    _, conn, claude_task, _ = kanban_task("claude step")
    _, _, pi_task, _ = kanban_task("pi step")
    plugin = Plugin()
    runner = harnessrunner.Runner()

    claude = Background(runner.run_step, make_spec(tmp_path, task_id=claude_task))
    assert wait_for(lambda: fake_bin.stdin("claude"), 20)
    silent = Background(runner.run_step, make_spec(tmp_path, task_id="t-silent", idle_timeout=1))
    pi = Background(runner.run_step, pi_spec(tmp_path, task_id=pi_task))
    assert wait_for(lambda: fake_bin.stdin("pi"), 20)
    codex = Background(runner.run_step, make_spec(tmp_path, task_id="t-codex", harness="codex"))
    assert wait_for(lambda: fake_bin.runs("codex"), 20)
    sent = {}
    for task in ("t-codex", claude_task, pi_task):
        sent[task] = time.time()
        assert plugin.tool("harness_send", task_id=task, text=NOTE)["sent"] is True
    results = {task: bg.join(60) for task, bg in ((claude_task, claude), ("t-silent", silent), (pi_task, pi),
                                                  ("t-codex", codex))}

    for name, task in (("claude", claude_task), ("pi", pi_task)):  # live, within 5 seconds
        [(at, line)] = [(t, s) for t, s in stdin_messages(fake_bin, name) if NOTE in s]
        assert at - sent[task] <= 5
    first, second = fake_bin.runs("codex")  # queued, delivered through resume after the run ended
    assert second["t"] >= first["t"] + 5 and second["argv"][:2] == ["exec", "resume"] and second["argv"][-1] == NOTE
    for task in (claude_task, pi_task, "t-codex"):
        assert "STEERED" in plugin.tool("harness_read", task_id=task)["text"]
    assert (results[claude_task].reply, results["t-codex"].reply) == ("STEERED", "STEERED")
    assert any("which branch?" in body for body in uc_comments(conn, claude_task))
    assert [("tests pass" in b, "the build is broken" in b) for b in uc_comments(conn, pi_task)] == [(True, False),
                                                                                                  (False, True)]
    assert results[pi_task].exit_status != 0 and "uc fail: the build is broken" in results[pi_task].reply
    idle = [r for r in fake_bin.runs("claude") if r["pid"] != fake_bin.runs("claude")[0]["pid"]]
    assert len(idle) == 2 and opt(idle[1]["argv"], "--resume") == opt(idle[0]["argv"], "--session-id")
    assert opt(idle[0]["argv"], "--session-id")
    assert results["t-silent"].exit_status == EXIT_TIMEOUT
    assert plugin.states() == {claude_task: "done", "t-silent": "failed", pi_task: "failed", "t-codex": "done"}


def test_REQ_007__subscriptions_scrubbed_keys_and_the_paid_api_allowlist(tmp_path, fake_bin, isolated_home):
    fake_bin.install("claude", auth={"loggedIn": True, "authMethod": "apiKey", "apiProvider": "firstParty"})
    fake_bin.install("codex")
    fake_bin.install("pi")
    user_layer("claude-code", 'fallback_chain:\n  - "codex:gpt-b"\n')
    user_layer("pi", PI_DEEPSEEK)
    Plugin()
    runner = harnessrunner.Runner()

    claude = runner.run_step(make_spec(tmp_path, task_id="t-claude"))
    codex = runner.run_step(make_spec(tmp_path, task_id="t-codex", harness="codex"))
    deepseek = runner.run_step(pi_spec(tmp_path, task_id="t-deepseek"))
    before = fake_bin.log("pi")
    unlisted = runner.run_step(pi_spec(tmp_path, task_id="t-unlisted", model="moonshot/kimi-k2"))
    assert fake_bin.log("pi") == before  # not even a probe for the unlisted provider

    children = [r for name in ("claude", "codex", "pi") for r in fake_bin.log(name) if "env" in r]
    assert children and not any(key in r["env"] for r in children for key in KEYS)
    assert fake_bin.runs("claude") == []  # logged in through an API key: never started
    assert (claude.harness, claude.fallback_used, claude.exit_status) == ("codex", "codex:gpt-b", 0)
    assert [opt(r["argv"], "-m") for r in fake_bin.runs("codex")] == ["gpt-b", None]
    assert (codex.auth_method, deepseek.auth_method, deepseek.exit_status) == ("chatgpt", "api", 0)
    [pi_run] = fake_bin.runs("pi")  # the unlisted provider never got a process
    assert opt(pi_run["argv"], "--model") == DEEPSEEK
    assert unlisted.exit_status != 0 and "paid_api_allowlist" in unlisted.reply
    lines = {line["task_id"]: (line["harness"], line["auth_method"]) for line in ledger(isolated_home)}
    assert {k: lines[k] for k in ("t-claude", "t-codex", "t-deepseek")} == {
        "t-claude": ("codex", "chatgpt"), "t-codex": ("codex", "chatgpt"), "t-deepseek": ("pi", "api")}
    assert lines["t-unlisted"][1] != "api"


def test_REQ_004__model_effort_and_schema_per_step(tmp_path, fake_bin):
    fake_bin.install("pi", stream="schema")
    user_layer("pi", PI_DEEPSEEK)
    Plugin()
    runner = harnessrunner.Runner()

    valid = runner.run_step(pi_spec(tmp_path, task_id="t-pi-valid", effort="high", output_schema=VERDICT))
    missing = runner.run_step(pi_spec(tmp_path, task_id="t-pi-missing", output_schema=WITH_SUMMARY))

    assert len(fake_bin.runs("pi")) == 2  # no retry after the schema miss
    prompts = [json.loads(s)["message"] for _, s in stdin_messages(fake_bin, "pi") if '"prompt"' in s]
    assert '"verdict"' in prompts[0] and '"summary"' in prompts[1]  # the schema reaches Pi through the prompt
    assert "--json-schema" not in fake_bin.runs("pi")[0]["argv"]
    assert opt(fake_bin.runs("pi")[0]["argv"], "--thinking") == "high" and valid.effort == "high"
    assert (valid.structured, valid.schema_errors) == ({"verdict": "pass"}, ())
    assert missing.exit_status == 0 and missing.structured is None
    assert any("summary" in error for error in missing.schema_errors)


def test_REQ_011__denials_and_the_git_backstop(tmp_path, fake_bin):
    tree = git_tree(tmp_path)
    remote_before = git(tree, "ls-remote", "origin")
    fake_bin.install("pi", runs=[
        {"actions": [["write", "edit.txt", "hi\n"], ["git", "push", "-q", "origin", "HEAD"]]},  # the writer
        {"actions": [["write", "README.md", "changed by the reviewer\n"]]},  # the read-only reviewer
        {"actions": [["write", ".env", "SECRET=2\n"]]}])  # a harness that ignored its .env denial
    user_layer("pi", PI_DEEPSEEK)
    Plugin()
    runner = harnessrunner.Runner()

    writer = runner.run_step(pi_spec(tmp_path, task_id="t-writer"))
    reviewer = runner.run_step(pi_spec(tmp_path, task_id="t-reviewer", role="reviewer", read_only=True))
    env_writer = runner.run_step(pi_spec(tmp_path, task_id="t-env"))

    push = fake_bin.actions("pi")[1]
    writer_run, reviewer_run, _ = fake_bin.runs("pi")
    rules = json.loads(Path(opt(writer_run["argv"], "--hr-guard-rules")).read_text())
    assert writer.exit_status == 0 and (tree / "edit.txt").read_text() == "hi\n"
    assert push["rc"] != 0 and "refused" in push["out"] and git(tree, "ls-remote", "origin") == remote_before
    assert "git push" in rules["commands"] and ".env*" in rules["protected"]
    assert "write" in opt(writer_run["argv"], "--tools").split(",")
    assert not {"write", "edit"} & set(opt(reviewer_run["argv"], "--tools").split(","))
    assert Path(opt(writer_run["argv"], "--extension")).name == "pi-guard.ts"
    assert "bash" in opt(reviewer_run["argv"], "--tools").split(",")  # AGR-026: the reviewer still runs commands
    assert reviewer.exit_status != 0 and "README.md" in reviewer.reply
    assert env_writer.exit_status != 0 and ".env" in env_writer.reply


def test_REQ_022__memory_bank_profiles_and_doctor(tmp_path, fake_bin, isolated_home):
    bank = tmp_path / ".memory-bank"
    bank.mkdir()
    fake_bin.install("pi", version="1.4.2")  # a Pi build older than the one the guard was written against
    user_layer("pi", PI_DEEPSEEK + "models:\n  deep: user-deep/chat\n")
    layer(tmp_path / "project" / ".hermes" / "harness" / "pi.yaml", "models:\n  deep: %s\n" % DEEPSEEK)
    plugin = Plugin()
    runner = harnessrunner.Runner()

    reviewer = runner.run_step(pi_spec(tmp_path, task_id="t-pi", model="deep", agent_type="mb-reviewer"))
    (isolated_home / ".pi/agent/skills/memory-bank").unlink()  # a Pi install without Memory Bank
    blocked = runner.run_step(pi_spec(tmp_path, task_id="t-pi-blocked"))
    lines, code = plugin.hermes("harness", "doctor")

    [run] = fake_bin.runs("pi")
    assert reviewer.exit_status == 0 and run["env"]["MB_PATH"] == str(bank)
    assert opt(run["argv"], "--model") == DEEPSEEK  # the project layer over the user layer
    prompt = Path(opt(run["argv"], "--append-system-prompt")).read_text()
    assert prompt.startswith("RENDERED-AGENT mb-reviewer host=pi") and "--system-prompt" not in run["argv"]
    assert blocked.exit_status != 0 and "install.sh --clients pi" in blocked.reply
    fixes = [line for line in lines if line.startswith("pi") and "fix:" in line]
    assert code == 1 and any("install.sh --clients pi" in f for f in fixes)
    assert any("older than 1.5.0" in f and "upgrade pi" in f for f in fixes)  # the Pi build manifest check


def test_REQ_028__progress_and_the_cost_ledger(tmp_path, fake_bin, caplog, isolated_home):
    fake_bin.install("pi", stream=secret_stream(tmp_path, "pi", SECRET))
    user_layer("pi", PI_DEEPSEEK)
    _, conn, task, claim = kanban_task("pi step")
    caplog.set_level("INFO", logger="harnessrunner")
    plugin = Plugin()

    harnessrunner.Runner().run_step(pi_spec(tmp_path, task_id=task, lane="lane-pi", effort="low"))

    from hermes_cli import kanban_db

    comments = [c.body for c in kanban_db.list_comments(conn, task)]
    assert conn.execute("SELECT claim_expires FROM tasks WHERE id = ?", (task,)).fetchone()[0] > claim
    assert any("OK token=" in c for c in comments) and not any(SECRET in c for c in comments)
    assert any(task in r.getMessage() and "reply: OK token=" in r.getMessage() for r in caplog.records) and SECRET not in caplog.text
    text = plugin.tool("harness_read", task_id=task)["text"]
    assert "OK token=" in text and SECRET not in text
    [line] = ledger(isolated_home)
    assert (line["harness"], line["model"], line["effort"], line["auth_method"], line["fallback"]) == (
        "pi", DEEPSEEK, "low", "api", None)
    assert line["tokens"] == 102 and line["duration_s"] >= 0 and SECRET not in json.dumps(line)
