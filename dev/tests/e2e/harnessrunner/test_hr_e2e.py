"""harness-runner e2e (Task 19): the eight scenarios of requirements.md, each driven from the plugin's entry points —
`register(ctx)` on a recording context and its harness_* tools, `hermes harness doctor`, and the Runner as consumers
import it (`harnessrunner.api`) — with fake `claude`, `codex` and `pi` on PATH, a temporary HERMES_HOME (and kanban
board) and a temporary repo. Each asserts what a user or a consumer sees: results, tool answers, the board, the
ledger, doctor's lines and the repo."""

import dataclasses
import json
import logging
import time
from pathlib import Path

from hermes_cli import kanban_db
from hr_e2e_steps import start, step, stdin_with
from hr_fakes import alive
from hr_it_plugin import DEEPSEEK, Hermes, ledger, uc_comments
from hr_steps import (Background, FakeClock, codex_config, git, git_tree, kanban_task, opt, secret_stream,
                      unknown_error_stream, wait_for)

from harnessrunner.process import EXIT_TIMEOUT
from harnessrunner.store import SessionStore

VERDICT = {"type": "object", "properties": {"verdict": {"type": "string"}}, "required": ["verdict"]}
WITH_SUMMARY = {**VERDICT, "properties": {**VERDICT["properties"], "summary": {"type": "string"}},
                "required": ["verdict", "summary"]}
SHAPE = {"reply", "step_file", "session_id", "harness", "model", "effort", "auth_method", "structured", "schema_errors",
         "tokens", "fallback_used", "exit_status"}
NOTE = "also cover the empty input"
KEYS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY")
CODEX_RESET = time.mktime(time.strptime("Nov 21, 2026 3:15 PM", "%b %d, %Y %I:%M %p"))  # recorded text, local time
LOST_FLAGS = {"codex": "Usage: codex\n", "codex_exec": "Usage: codex exec\n",
              "codex_exec_resume": "Usage: codex exec resume\n"}
SECRET = "sk-ant-api03-ENDTOENDSECRETENDTOENDSECRET000000"


def warnings_of(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


def test_REQ_001__one_contract_across_three_harnesses(tmp_path, fake_bin):
    plugin, runner = start(fake_bin, claude={}, codex={"runs": [{"hang": 120}, {}]},
                           pi={"runs": [{"hang": 60, "spawn_child": True}]})
    review = step(tmp_path, task_id="t-claude", role="reviewer", prompt="Review the diff")

    first = runner.run_step(review)
    fix = runner.run_step(dataclasses.replace(review, prompt="Fix the finding", session_id=first.session_id))
    hermes = Hermes(tmp_path, task_id="t-codex", role="reviewer", harness="codex", prompt="Review the diff")
    try:
        sid = wait_for(lambda: fake_bin.runs("codex") and (rec := SessionStore().load("t-codex") or {}).get("started")
                       and rec.get("session_id"), 30)
        assert sid
        hermes.crash()
        resumed = plugin.tool("harness_resume", task_id="t-codex")  # the restarted Hermes resumes the step
    finally:
        hermes.crash()
    pi = Background(runner.run_step, dataclasses.replace(review, task_id="t-pi", harness="pi", model=DEEPSEEK))
    assert wait_for(lambda: fake_bin.runs("pi"), 30)
    asked = time.time()
    assert plugin.tool("harness_stop", task_id="t-pi") == {"task_id": "t-pi", "stopped": True}
    stopped = pi.join(15)

    assert set(resumed) == SHAPE and all(set(dataclasses.asdict(r)) == SHAPE for r in (first, fix, stopped))
    assert fix.session_id == first.session_id and (first.exit_status, fix.exit_status) == (0, 0)
    assert (resumed["harness"], resumed["exit_status"]) == ("codex", 0)
    assert fake_bin.runs("codex")[1]["argv"][:3] == ["exec", "resume", sid] and resumed["session_id"] == sid
    [pi_run] = fake_bin.runs("pi")
    assert stopped.harness == "pi" and stopped.exit_status != 0 and time.time() - asked <= 10
    assert wait_for(lambda: not any(alive(pid) for pid in (pi_run["pid"], pi_run["child_pid"])), asked + 10 - time.time()) \
        and time.time() - asked <= 10
    assert plugin.states() == {"t-claude": "done", "t-codex": "done", "t-pi": "stopped"}


def test_REQ_003__steering_idle_timeout_tools_and_the_uc_bridge(tmp_path, fake_bin):
    plugin, runner = start(
        fake_bin, claude={"runs": [{"stream": "steered", "hang": 10, "actions": [["uc", "send", "ready for review"]]}]},
        pi={"runs": [{"hang": 10, "actions": [["uc", "ask", "which branch?"]]}, {"silent": 60}]},
        codex={"runs": [{"hang": 5}, {"stream": "resume_steer"}]})
    _, conn, claude_task, _ = kanban_task("claude step")
    _, _, pi_task, _ = kanban_task("pi step")

    claude = Background(runner.run_step, step(tmp_path, task_id=claude_task))
    pi = Background(runner.run_step, step(tmp_path, "pi", task_id=pi_task))
    assert wait_for(lambda: fake_bin.stdin("claude") and fake_bin.stdin("pi"), 20)
    silent = Background(runner.run_step, step(tmp_path, "pi", task_id="t-silent", idle_timeout=1))
    codex = Background(runner.run_step, step(tmp_path, "codex", task_id="t-codex"))
    assert wait_for(lambda: fake_bin.runs("codex"), 20)
    sent = {}
    for task in ("t-codex", claude_task, pi_task):
        sent[task] = time.time()
        assert plugin.tool("harness_send", task_id=task, text=NOTE, mode="steer")["sent"] is True
    done = {t: bg.join(60) for t, bg in ((claude_task, claude), (pi_task, pi), ("t-silent", silent), ("t-codex", codex))}

    assert [t - sent[claude_task] <= 5 for t in stdin_with(fake_bin, "claude", NOTE)] == [True]
    assert [t - sent[pi_task] <= 5 for t in stdin_with(fake_bin, "pi", NOTE)] == [True]
    assert fake_bin.runs("codex")[1]["argv"][-1] == NOTE  # queued, then delivered through resume
    assert all(done[t].reply == "STEERED" and done[t].exit_status == 0 for t in (claude_task, pi_task, "t-codex"))
    assert all("STEERED" in plugin.tool("harness_read", task_id=t)["text"] for t in (claude_task, pi_task, "t-codex"))
    assert any("ready for review" in body for body in uc_comments(conn, claude_task))
    assert any("which branch?" in body for body in uc_comments(conn, pi_task))
    stalled = fake_bin.runs("pi")[1:]
    assert len(stalled) == 2 and opt(stalled[1]["argv"], "--session") == opt(stalled[0]["argv"], "--session-id")
    assert opt(stalled[0]["argv"], "--session-id")
    assert done["t-silent"].exit_status == EXIT_TIMEOUT
    assert plugin.states() == {claude_task: "done", pi_task: "done", "t-silent": "failed", "t-codex": "done"}


def test_REQ_004__model_effort_and_schema_per_step(tmp_path, fake_bin, caplog):
    caplog.set_level(logging.WARNING)
    _, runner = start(fake_bin, layers={"codex": "efforts:\n  xhigh: null\n"}, claude={"stream": "schema"},
                      codex={"stream": "schema"}, pi={"stream": "schema"})

    claude = runner.run_step(step(tmp_path, task_id="t-claude", model="opus", effort="high", output_schema=VERDICT))
    codex = runner.run_step(step(tmp_path, "codex", task_id="t-codex", model="gpt-5.6-sol", effort="xhigh",
                                 output_schema=VERDICT))
    pi = runner.run_step(step(tmp_path, "pi", task_id="t-pi", effort="low", output_schema=WITH_SUMMARY))

    assert (claude.model, claude.effort, claude.structured) == ("claude-opus-5-5", "high", {"verdict": "pass"})
    assert (codex.model, codex.effort, codex.structured) == ("gpt-5.6-sol", "high", {"verdict": "pass"})
    ca, xa = fake_bin.runs("claude")[0]["argv"], fake_bin.runs("codex")[0]["argv"]
    assert (opt(ca, "--model"), opt(ca, "--effort"), json.loads(opt(ca, "--json-schema"))) == (
        "claude-opus-5-5", "high", VERDICT)
    assert (opt(xa, "-m"), codex_config(xa)["model_reasoning_effort"],
            json.loads(Path(opt(xa, "--output-schema")).read_text())) == ("gpt-5.6-sol", "high", VERDICT)
    assert "codex lacks effort xhigh; using high" in warnings_of(caplog)
    assert pi.exit_status == 0 and pi.structured is None and any("summary" in e for e in pi.schema_errors)
    assert len(fake_bin.runs("pi")) == 1 and '"summary"' in json.loads(fake_bin.stdin("pi")[0]["stdin"])["message"]


def test_REQ_007__subscriptions_scrubbed_keys_and_the_paid_api_allowlist(tmp_path, fake_bin, isolated_home):
    plugin, runner = start(fake_bin, layers={"claude-code": 'fallback_chain:\n  - "codex:gpt-b"\n'}, codex={}, pi={},
                           claude={"auth": {"loggedIn": True, "authMethod": "apiKey", "apiProvider": "firstParty"}})

    claude = runner.run_step(step(tmp_path, task_id="t-claude"))
    codex = runner.run_step(step(tmp_path, "codex", task_id="t-codex"))
    deepseek = runner.run_step(step(tmp_path, "pi", task_id="t-deepseek"))
    before = fake_bin.log("pi")
    unlisted = runner.run_step(step(tmp_path, "pi", task_id="t-unlisted", model="moonshot/kimi-k2"))
    assert fake_bin.log("pi") == before  # the unlisted provider never got a process, not even a probe

    children = [r["env"] for name in ("claude", "codex", "pi") for r in fake_bin.log(name) if "env" in r]
    assert children and not any(key in env for env in children for key in KEYS)
    assert fake_bin.runs("claude") == [] and (claude.harness, claude.fallback_used) == ("codex", "codex:gpt-b")
    assert (codex.auth_method, deepseek.auth_method) == ("chatgpt", "api")
    assert unlisted.exit_status != 0 and "moonshot" in unlisted.reply and "paid_api_allowlist" in unlisted.reply
    assert {x["task_id"]: x["auth_method"] for x in ledger(isolated_home) if x["exit_status"] == 0} == {
        "t-claude": "chatgpt", "t-codex": "chatgpt", "t-deepseek": "api"}
    assert plugin.states() == {"t-claude": "done", "t-codex": "done", "t-deepseek": "done", "t-unlisted": "failed"}


def test_REQ_011__denials_and_the_git_backstop(tmp_path, fake_bin):
    tree = git_tree(tmp_path)
    remote = git(tree, "ls-remote", "origin")
    writes = [["write", "edit.txt", "hi\n"], ["git", "push", "origin", "HEAD"], ["write", ".env", "SECRET=2\n"]]
    _, runner = start(fake_bin, claude={"runs": [{"actions": writes}]}, codex={"stream": "network_on"},
                      pi={"runs": [{"actions": [["git", "status", "--short"], ["write", "README.md", "reviewed\n"]]}]})

    writer = runner.run_step(step(tmp_path, task_id="t-writer"))
    reviewer = runner.run_step(step(tmp_path, "pi", task_id="t-reviewer", role="reviewer", read_only=True))
    research = runner.run_step(step(tmp_path, "codex", task_id="t-research", network=None))  # the default
    offline = runner.run_step(step(tmp_path, "codex", task_id="t-offline", network=False))

    _, push, _ = fake_bin.actions("claude")
    tests_run, _ = fake_bin.actions("pi")
    assert (tree / "edit.txt").read_text() == "hi\n" and push["rc"] != 0 and "refused" in push["out"]
    assert git(tree, "ls-remote", "origin") == remote
    assert writer.exit_status != 0 and ".env" in writer.reply  # the .env edit the harness should have refused
    deny = json.loads(Path(opt(fake_bin.runs("claude")[0]["argv"], "--settings")).read_text())["permissions"]["deny"]
    assert {"Edit(.env*)", "Write(.env*)"} <= set(deny)
    assert tests_run["rc"] == 0 and reviewer.exit_status != 0 and "README.md" in reviewer.reply
    network = [codex_config(r["argv"])["sandbox_workspace_write.network_access"] for r in fake_bin.runs("codex")]
    assert network == ["true", "false"] and research.exit_status == 0 == offline.exit_status


def test_REQ_015__usage_limits_pause_and_rate_limits(tmp_path, fake_bin):
    clock = FakeClock(CODEX_RESET - 7200)
    plugin, runner = start(
        fake_bin, layers={"codex": 'fallback_chain:\n  - "pi:%s"\n  - "claude-code:opus"\n  - "codex:gpt-b"\n'
                          % DEEPSEEK}, runner_args={"clock": clock.clock, "sleep": clock.sleep}, claude={},
        codex={"runs": [{"stream": "usage_limit"}, {"stream": "usage_limit"}, {},
                        {"stream": unknown_error_stream(tmp_path)}]}, pi={"runs": [{"stream": "rate_limit_429"}, {}]})

    runner.run_step(step(tmp_path, task_id="t-exec", lane="lane-1"))
    review = runner.run_step(step(tmp_path, "codex", task_id="t-review", role="reviewer", lane="lane-1", model="gpt-a"))
    paused = sum(clock.sleeps)
    rate = runner.run_step(step(tmp_path, "pi", task_id="t-429"))
    backoff = sum(clock.sleeps) - paused
    unknown = runner.run_step(step(tmp_path, "codex", task_id="t-unknown"))

    assert [opt(r["argv"], "-m") for r in fake_bin.runs("codex")[:3]] == ["gpt-a", "gpt-b", "gpt-a"]
    assert len(fake_bin.runs("claude")) == 1  # the reviewer never moved to the executor's family
    assert (review.exit_status, review.model) == (0, "gpt-a") and 7200 <= paused <= 7260
    assert len(fake_bin.runs("pi")) == 2  # the 429 step and its retry: no subscription limit fell back to Pi
    assert rate.exit_status == 0 and 300 <= backoff <= 900
    assert unknown.exit_status != 0 and "internal server error" in unknown.reply
    assert sum(clock.sleeps) == paused + backoff
    assert plugin.states() == {"t-exec": "done", "t-review": "done", "t-429": "done", "t-unknown": "failed"}


def test_REQ_022__memory_bank_profiles_and_doctor(tmp_path, fake_bin, isolated_home, caplog):
    bank = tmp_path / ".memory-bank"
    bank.mkdir()
    (tmp_path / "project" / ".hermes" / "harness").mkdir(parents=True)
    (tmp_path / "project" / ".hermes" / "harness" / "claude-code.yaml").write_text("models:\n  opus: project-opus\n")
    caplog.set_level(logging.WARNING)
    _, runner = start(fake_bin, layers={"claude-code": "models:\n  opus: user-opus\n  haiku: user-haiku\n"},
                      claude={}, codex={}, pi={})

    for harness, model in (("claude-code", "opus"), ("codex", None), ("pi", DEEPSEEK)):
        assert runner.run_step(step(tmp_path, harness, task_id="t-" + harness, model=model,
                                    agent_type="mb-reviewer")).exit_status == 0
    fake_bin.install("codex", help=LOST_FLAGS)  # Codex updated to a build that lost a flag
    (isolated_home / ".pi/agent/skills/memory-bank").unlink()  # a Pi install without Memory Bank
    plugin, restarted = start(fake_bin)  # Hermes restarts
    lost = restarted.run_step(step(tmp_path, "codex", task_id="t-codex-lost"))
    blocked = restarted.run_step(step(tmp_path, "pi", task_id="t-pi-blocked"))
    lines, code = plugin.hermes("harness", "doctor")

    runs = [fake_bin.runs(name)[0] for name in ("claude", "codex", "pi")]
    assert {r["env"]["MB_PATH"] for r in runs} == {str(bank)} and opt(runs[0]["argv"], "--model") == "project-opus"
    assert "RENDERED-AGENT mb-reviewer host=codex" in codex_config(runs[1]["argv"])["developer_instructions"]
    assert opt(runs[0]["argv"], "--append-system-prompt").startswith("RENDERED-AGENT mb-reviewer host=claude")
    assert Path(opt(runs[2]["argv"], "--append-system-prompt")).read_text().startswith(
        "RENDERED-AGENT mb-reviewer host=pi")
    assert lost.exit_status != 0 and any(w.startswith("codex disabled") for w in warnings_of(caplog))
    assert blocked.exit_status != 0 and "install.sh --clients pi" in blocked.reply and len(fake_bin.runs("pi")) == 1
    fixes = [line for line in lines if "fix:" in line]
    assert code == 1 and "claude-code: ok" in lines
    assert any(f.startswith("codex") and "upgrade" in f for f in fixes)
    assert any(f.startswith("pi") and "install.sh --clients pi" in f for f in fixes)


def test_REQ_028__progress_and_the_cost_ledger(tmp_path, fake_bin, caplog, isolated_home):
    caplog.set_level(logging.INFO, logger="harnessrunner")
    _, conn, claude_task, claude_claim = kanban_task("claude step")
    _, _, pi_task, pi_claim = kanban_task("pi step")
    plugin, runner = start(fake_bin, claude={"stream": secret_stream(tmp_path, "claude", SECRET)},
                           pi={"stream": secret_stream(tmp_path, "pi", SECRET)})

    runner.run_step(step(tmp_path, task_id=claude_task, lane="lane-claude", model="opus", effort="high"))
    runner.run_step(step(tmp_path, "pi", task_id=pi_task, lane="lane-pi", effort="low"))

    for task, claim in ((claude_task, claude_claim), (pi_task, pi_claim)):
        comments = [c.body for c in kanban_db.list_comments(conn, task)]
        expires = conn.execute("SELECT claim_expires FROM tasks WHERE id = ?", (task,)).fetchone()[0]
        assert expires > claim and any("OK token=" in c for c in comments)
        assert not any(SECRET in c for c in comments) and any(task in r.getMessage() and "reply: OK token=" in r.getMessage() for r in caplog.records)
        text = plugin.tool("harness_read", task_id=task)["text"]
        assert "OK token=" in text and SECRET not in text
    assert SECRET not in caplog.text
    lines = ledger(isolated_home)
    assert [(x["task_id"], x["harness"], x["model"], x["effort"], x["auth_method"], x["fallback"]) for x in lines] \
        == [(claude_task, "claude-code", "claude-opus-5-5", "high", "claude.ai", None),
            (pi_task, "pi", DEEPSEEK, "low", "api", None)]
    assert all(isinstance(x["tokens"], int) and x["duration_s"] >= 0 and SECRET not in str(x) for x in lines)
