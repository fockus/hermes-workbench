"""Progress, kanban and the cost ledger (Task 12; REQ-028): the stream of each step becomes kanban
heartbeats and comments on the step's task and console lines, with secrets masked, and every finished
step adds one line to `$HERMES_HOME/harness/ledger.jsonl` (0600)."""

import json
import logging
import stat

from hermes_cli import kanban_db
from hr_steps import FakeClock, claim_expires, kanban_task, make_spec, secret_stream

from harnessrunner import observe
from harnessrunner.adapters import Event
from harnessrunner.runner import Runner

SECRET = "sk-ant-api03-OBSERVESECRETOBSERVESECRET000000"
FIELDS = {"harness", "model", "effort", "auth_method", "tokens", "duration_s", "fallback"}


def ledger(home) -> list[dict]:
    path = home / ".hermes" / "harness" / "ledger.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_observe_kanban_heartbeat_and_comments_follow_the_stream(tmp_path, fake_bin):
    fake_bin.install("claude", stream=secret_stream(tmp_path, "claude", SECRET))
    fake_bin.install("codex", stream=secret_stream(tmp_path, "codex", SECRET))
    _, conn, claude_task, claude_before = kanban_task("claude step")
    _, _, codex_task, codex_before = kanban_task("codex step")
    runner = Runner()

    runner.run_step(make_spec(tmp_path, task_id=claude_task))
    runner.run_step(make_spec(tmp_path, task_id=codex_task, harness="codex"))

    for task, before in ((claude_task, claude_before), (codex_task, codex_before)):
        comments = [c.body for c in kanban_db.list_comments(conn, task)]
        assert claim_expires(conn, task) > before
        assert any("OK token=" in c for c in comments)
        assert not any(SECRET in c for c in comments)


def test_observe_console_lines_and_stream_log_are_masked(tmp_path, fake_bin, caplog, isolated_home):
    fake_bin.install("claude", stream=secret_stream(tmp_path, "claude", SECRET))
    caplog.set_level(logging.INFO, logger="harnessrunner")

    Runner().run_step(make_spec(tmp_path, task_id="t-console"))

    stream = observe.stream_path("t-console")
    assert "t-console" in caplog.text and "OK token=" in caplog.text
    assert "OK token=" in stream.read_text()
    assert SECRET not in caplog.text and SECRET not in stream.read_text()
    assert stat.S_IMODE(stream.stat().st_mode) == 0o600


def test_observe_ledger_one_line_per_finished_step_with_every_field(tmp_path, fake_bin, isolated_home):
    fake_bin.install("claude")
    fake_bin.install("codex")
    runner = Runner()

    runner.run_step(make_spec(tmp_path, task_id="t-1", model="opus", effort="high"))
    runner.run_step(make_spec(tmp_path, task_id="t-2", harness="codex", effort="max"))

    lines = ledger(isolated_home)
    path = isolated_home / ".hermes" / "harness" / "ledger.jsonl"
    assert len(lines) == 2 and all(FIELDS <= set(line) for line in lines)
    assert [(x["task_id"], x["harness"], x["model"], x["effort"], x["auth_method"], x["fallback"]) for x in lines] \
        == [("t-1", "claude-code", "claude-opus-5-5", "high", "claude.ai", None),
            ("t-2", "codex", "", "xhigh", "chatgpt", None)]
    assert all(isinstance(x["tokens"], int) and x["duration_s"] >= 0 for x in lines)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_observe_ledger_records_a_refused_step_and_its_fallback(tmp_path, fake_bin, isolated_home):
    fake_bin.install("claude", auth={"loggedIn": True, "authMethod": "apiKey"})
    fake_bin.install("codex")
    (isolated_home / ".hermes" / "harness").mkdir(parents=True, exist_ok=True)
    (isolated_home / ".hermes" / "harness" / "claude-code.yaml").write_text('fallback_chain: ["codex:gpt-5.6-sol"]\n')

    Runner().run_step(make_spec(tmp_path, task_id="t-refused"))

    (line,) = ledger(isolated_home)
    assert (line["harness"], line["auth_method"], line["fallback"]) == ("codex", "chatgpt", "codex:gpt-5.6-sol")


def test_observe_ledger_duration_uses_the_runner_clock(tmp_path, fake_bin, isolated_home):
    fake_bin.install("claude")
    clock = FakeClock(1000.0)

    Runner(clock=clock.clock, sleep=clock.sleep).run_step(make_spec(tmp_path, task_id="t-clock"))

    assert ledger(isolated_home)[0]["duration_s"] == 0


def test_observe_heartbeat_is_throttled_per_task(tmp_path, monkeypatch, fake_bin):
    _, _, task, _ = kanban_task()
    beats, now = [], [0.0]
    real = kanban_db.heartbeat_claim
    monkeypatch.setattr(kanban_db, "heartbeat_claim", lambda conn, t, **kw: beats.append(t) or real(conn, t, **kw))
    progress = observe.Progress(clock=lambda: now[0])
    progress.start(make_spec(tmp_path, task_id=task))

    for at in (0.0, 10.0, observe.HEARTBEAT_EVERY + 1):
        now[0] = at
        progress(task, Event("progress", text="working"))

    assert beats == [task, task]


def test_observe_step_outside_kanban_leaves_the_board_alone(tmp_path, fake_bin, isolated_home):
    fake_bin.install("claude")

    result = Runner().run_step(make_spec(tmp_path, task_id="not-a-kanban-task"))

    assert result.exit_status == 0
    assert not list((isolated_home / ".hermes").rglob("kanban.db"))


def test_a_canary_in_stderr_and_step_metadata_reaches_no_console_stream_ledger_or_run_file(tmp_path, fake_bin,
                                                                                         caplog, isolated_home):
    canary = "sk-ant-api03-CANARYCANARYCANARYCANARY0000000000"
    fake_bin.install("claude", runs=[{"stderr": "debug: using token %s" % canary}])
    caplog.set_level(logging.DEBUG, logger="harnessrunner")

    result = Runner().run_step(make_spec(tmp_path, task_id="t-canary", model=canary, lane="lane-" + canary))

    harness_home = isolated_home / ".hermes" / "harness"
    files = [p for p in (harness_home / "runs").rglob("*") if p.is_file()] + [harness_home / "ledger.jsonl"]
    assert result.exit_status == 0, result.reply
    assert canary not in caplog.text
    assert [str(p) for p in files if canary in p.read_text(errors="replace")] == []
    assert "lane-" in ledger(isolated_home)[0]["lane"]
