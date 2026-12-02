"""Phase 1 integration (Task 17): scenarios 3, 5, 6, 7 and 8 of requirements.md over the real wiring of
Task 16 — `harnessrunner.register(ctx)` with a PluginContext stand-in, the package's Runner, the registered
harness_* tools and `hermes harness doctor` — with Claude Code and Codex faked at the process boundary only
(fake CLIs replaying the recorded streams, a temporary git repo and kanban board). The Pi parts and the uc
bridge (scenarios 1, 2 and 4 in full) and the Pi build-manifest check of REQ-027 belong to phase 2."""

import argparse
import contextlib
import io
import json
import logging
import os
import time
from pathlib import Path

from hermes_cli import kanban_db
from hr_steps import (FakeClock, claim_expires, codex_config, git, git_tree, kanban_task, make_spec, opt,
                      secret_stream, unknown_error_stream)

import harnessrunner

VERDICT = {"type": "object", "properties": {"verdict": {"type": "string"}}, "required": ["verdict"],
           "additionalProperties": False}
WITH_SUMMARY = {**VERDICT, "properties": {**VERDICT["properties"], "summary": {"type": "string"}},
                "required": ["verdict", "summary"]}
LOST_FLAGS = {"codex": "Usage: codex\n", "codex_exec": "Usage: codex exec\n",
              "codex_exec_resume": "Usage: codex exec resume\n"}
CODEX_RESET = time.mktime(time.strptime("Nov 21, 2026 3:15 PM", "%b %d, %Y %I:%M %p"))  # recorded text, local time
SECRET = "sk-ant-api03-PHASEONESECRETPHASEONESECRET0000"
LEDGER_FIELDS = {"harness", "model", "effort", "auth_method", "tokens", "duration_s", "fallback"}


class Plugin:
    """What `register(ctx)` hands to Hermes' PluginContext, used the way Hermes uses it."""

    def __init__(self):
        self.tools, self.cli = {}, {}
        harnessrunner.register(self)

    def register_tool(self, name, toolset, schema, handler, check_fn=None, requires_env=None, is_async=False,
                      description="", emoji="", override=False):
        self.tools[name] = handler

    def register_cli_command(self, name, help, setup_fn, handler_fn=None, description=""):
        self.cli[name] = (setup_fn, handler_fn)

    def tool(self, name: str, **args):
        return json.loads(self.tools[name](args))

    def hermes(self, *argv: str) -> tuple[list[str], int]:
        setup, handler = self.cli[argv[0]]
        parser = argparse.ArgumentParser(prog="hermes " + argv[0])
        setup(parser)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = handler(parser.parse_args(list(argv[1:])))
        return out.getvalue().splitlines(), code


def layer(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def user_layer(harness: str, text: str) -> None:
    layer(Path(os.environ["HERMES_HOME"]) / "harness" / (harness + ".yaml"), text)


def warnings_of(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


def test_REQ_004__model_effort_and_schema_per_step(tmp_path, fake_bin, caplog):
    fake_bin.install("claude", stream="schema")
    fake_bin.install("codex", stream="schema")
    user_layer("codex", "efforts:\n  xhigh: null\n  medium: null\n")  # this Codex lacks xhigh and medium
    caplog.set_level(logging.WARNING)
    Plugin()
    runner = harnessrunner.Runner()

    claude = runner.run_step(make_spec(tmp_path, task_id="t-claude", model="opus", effort="high",
                                       output_schema=VERDICT))
    codex = runner.run_step(make_spec(tmp_path, task_id="t-codex", harness="codex", model="gpt-5.6-sol",
                                      effort="xhigh", output_schema=WITH_SUMMARY))
    nearer = runner.run_step(make_spec(tmp_path, task_id="t-medium", harness="codex", effort="medium"))

    [claude_run] = fake_bin.runs("claude")
    codex_run, medium_run = fake_bin.runs("codex")  # no retry after the schema miss
    assert (opt(claude_run["argv"], "--model"), opt(claude_run["argv"], "--effort")) == ("claude-opus-5-5", "high")
    assert json.loads(opt(claude_run["argv"], "--json-schema")) == VERDICT
    assert (claude.structured, claude.schema_errors, claude.effort) == ({"verdict": "pass"}, (), "high")
    assert opt(codex_run["argv"], "-m") == "gpt-5.6-sol"
    assert json.loads(Path(opt(codex_run["argv"], "--output-schema")).read_text()) == WITH_SUMMARY
    # xhigh: no higher level in Codex, so the highest lower one; medium: the nearest higher one
    assert (codex_config(codex_run["argv"])["model_reasoning_effort"], codex.effort) == ("high", "high")
    assert (codex_config(medium_run["argv"])["model_reasoning_effort"], nearer.effort) == ("high", "high")
    assert {"codex lacks effort xhigh; using high", "codex lacks effort medium; using high"} <= set(
        warnings_of(caplog))
    assert codex.exit_status == 0 and codex.structured is None
    assert any("summary" in error for error in codex.schema_errors)


def test_REQ_011__denials_and_the_git_backstop(tmp_path, fake_bin):
    tree = git_tree(tmp_path)
    remote_before = git(tree, "ls-remote", "origin")
    fake_bin.install("claude", runs=[
        {"actions": [["write", "edit.txt", "hi\n"], ["git", "push", "-q", "origin", "HEAD"]]},  # the writer
        {"actions": [["write", "README.md", "changed by the reviewer\n"]]},  # the read-only reviewer
        {"actions": [["write", ".env", "SECRET=2\n"]]}])  # a harness that ignored its .env denial
    fake_bin.install("codex", stream="network_on")
    Plugin()
    runner = harnessrunner.Runner()

    writer = runner.run_step(make_spec(tmp_path, task_id="t-writer"))
    reviewer = runner.run_step(make_spec(tmp_path, task_id="t-reviewer", role="reviewer", read_only=True))
    env_writer = runner.run_step(make_spec(tmp_path, task_id="t-env"))
    research = runner.run_step(make_spec(tmp_path, task_id="t-research", harness="codex", network=True))
    offline = runner.run_step(make_spec(tmp_path, task_id="t-offline", harness="codex"))

    push = fake_bin.actions("claude")[1]
    deny = json.loads(Path(opt(fake_bin.runs("claude")[0]["argv"], "--settings")).read_text())["permissions"]["deny"]
    assert writer.exit_status == 0 and (tree / "edit.txt").read_text() == "hi\n"
    assert push["rc"] != 0 and "refused" in push["out"] and git(tree, "ls-remote", "origin") == remote_before
    assert {"Bash(git push:*)", "Edit(.env*)", "Write(.env*)", "Read(.env*)"} <= set(deny)
    assert reviewer.exit_status != 0 and "README.md" in reviewer.reply
    assert env_writer.exit_status != 0 and ".env" in env_writer.reply
    network = [codex_config(run["argv"])["sandbox_workspace_write.network_access"] for run in fake_bin.runs("codex")]
    assert network == ["true", "false"] and research.exit_status == 0 == offline.exit_status


def test_REQ_015__usage_limits_pause_and_rate_limits(tmp_path, fake_bin):
    fake_bin.install("claude", runs=[{}, {"stream": "rate_limit_429"}, {}])
    fake_bin.install("codex", runs=[{"stream": "usage_limit"}, {"stream": "usage_limit"}, {},
                                    {"stream": unknown_error_stream(tmp_path)}])
    user_layer("codex", 'fallback_chain:\n  - "claude-code:opus"\n  - "codex:gpt-b"\n')
    clock = FakeClock(CODEX_RESET - 7200)
    plugin = Plugin()
    runner = harnessrunner.Runner(clock=clock.clock, sleep=clock.sleep)

    runner.run_step(make_spec(tmp_path, task_id="t-exec", role="executor", lane="lane-1"))
    review = runner.run_step(make_spec(tmp_path, task_id="t-review", role="reviewer", lane="lane-1",
                                       harness="codex", model="gpt-a"))
    paused = sum(clock.sleeps)
    rate = runner.run_step(make_spec(tmp_path, task_id="t-429"))
    backoff = sum(clock.sleeps) - paused
    unknown = runner.run_step(make_spec(tmp_path, task_id="t-unknown", harness="codex"))

    first, second, third, fourth = fake_bin.runs("codex")
    assert [opt(run["argv"], "-m") for run in (first, second, third)] == ["gpt-a", "gpt-b", "gpt-a"]
    assert len(fake_bin.runs("claude")) == 3  # executor, 429, retry: claude-code:opus was never the reviewer
    assert third["argv"][:2] == ["exec", "resume"] and 7200 <= paused <= 7200 + 60
    assert (review.exit_status, review.model) == (0, "gpt-a")
    assert rate.exit_status == 0 and 300 <= backoff <= 900
    assert unknown.exit_status != 0 and "internal server error" in unknown.reply
    assert sum(clock.sleeps) == paused + backoff  # no wait for the unknown error
    assert fourth["argv"][:2] == ["exec", "--json"] and unknown.fallback_used is None
    states = {step["task_id"]: step["state"] for step in plugin.tool("harness_list")}
    assert states == {"t-exec": "done", "t-review": "done", "t-429": "done", "t-unknown": "failed"}


def test_REQ_022__memory_bank_profiles_and_doctor(tmp_path, fake_bin, caplog, isolated_home):
    bank = tmp_path / ".memory-bank"
    bank.mkdir()
    fake_bin.install("claude")
    fake_bin.install("codex")
    user_layer("claude-code", "models:\n  opus: user-opus\n  haiku: user-haiku\n")
    layer(tmp_path / "project" / ".hermes" / "harness" / "claude-code.yaml", "models:\n  opus: project-opus\n")
    user_layer("pi", "paid_api_allowlist: [deepseek]\n")
    fake_bin.install("pi")
    (isolated_home / ".pi/agent/skills/memory-bank").unlink()  # a Pi install without Memory Bank
    caplog.set_level(logging.WARNING)
    Plugin()
    runner = harnessrunner.Runner()

    runner.run_step(make_spec(tmp_path, task_id="t-opus", model="opus", effort="high", agent_type="mb-reviewer"))
    runner.run_step(make_spec(tmp_path, task_id="t-haiku", model="haiku"))
    runner.run_step(make_spec(tmp_path, task_id="t-codex", harness="codex", agent_type="mb-reviewer"))
    fake_bin.install("codex", help=LOST_FLAGS)  # Codex updated to a build that lost a flag; Hermes restarts
    plugin = Plugin()
    lost = harnessrunner.Runner().run_step(make_spec(tmp_path, task_id="t-codex-lost", harness="codex"))
    lines, code = plugin.hermes("harness", "doctor")

    opus, haiku = fake_bin.runs("claude")
    [codex] = fake_bin.runs("codex")
    assert {run["env"]["MB_PATH"] for run in (opus, haiku, codex)} == {str(bank)}
    assert opt(opus["argv"], "--append-system-prompt").startswith(
        "RENDERED-AGENT mb-reviewer host=claude") and "--system-prompt" not in opus["argv"]
    assert "RENDERED-AGENT mb-reviewer host=codex" in codex_config(codex["argv"])["developer_instructions"]
    assert (opt(opus["argv"], "--model"), opt(opus["argv"], "--effort")) == ("project-opus", "high")
    assert opt(haiku["argv"], "--model") == "user-haiku"
    assert lost.exit_status != 0 and "codex" in lost.reply
    assert any(w.startswith("codex disabled") for w in warnings_of(caplog))
    fixes = [line for line in lines if "fix:" in line]
    assert code == 1 and "claude-code: ok" in lines
    assert any(f.startswith("codex") and ("upgrade" in f or "install" in f) for f in fixes)
    assert any(f.startswith("pi") and "install.sh --clients pi" in f for f in fixes)


def test_REQ_028__progress_and_the_cost_ledger(tmp_path, fake_bin, caplog, isolated_home):
    fake_bin.install("claude", stream=secret_stream(tmp_path, "claude", SECRET))
    fake_bin.install("codex", stream=secret_stream(tmp_path, "codex", SECRET))
    _, conn, claude_task, claude_claim = kanban_task("claude step")
    _, _, codex_task, codex_claim = kanban_task("codex step")
    caplog.set_level(logging.INFO, logger="harnessrunner")
    plugin = Plugin()
    runner = harnessrunner.Runner()

    runner.run_step(make_spec(tmp_path, task_id=claude_task, lane="lane-claude", model="opus", effort="high"))
    runner.run_step(make_spec(tmp_path, task_id=codex_task, lane="lane-codex", harness="codex", effort="low"))

    for task, claim in ((claude_task, claude_claim), (codex_task, codex_claim)):
        comments = [c.body for c in kanban_db.list_comments(conn, task)]
        assert claim_expires(conn, task) > claim
        assert any("OK token=" in c for c in comments) and not any(SECRET in c for c in comments)
        assert task in caplog.text
        assert "OK token=" in plugin.tool("harness_read", task_id=task)["text"]
    assert SECRET not in caplog.text
    ledger = [json.loads(line) for line in (isolated_home / ".hermes/harness/ledger.jsonl").read_text().splitlines()]
    assert [(x["task_id"], x["harness"], x["model"], x["effort"], x["auth_method"], x["fallback"]) for x in ledger] \
        == [(claude_task, "claude-code", "claude-opus-5-5", "high", "claude.ai", None),
            (codex_task, "codex", "", "low", "chatgpt", None)]
    assert all(LEDGER_FIELDS <= set(x) and isinstance(x["tokens"], int) and x["duration_s"] >= 0 for x in ledger)
    assert SECRET not in json.dumps(ledger)
