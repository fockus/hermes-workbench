"""The Runner around a launch (REQ-003, REQ-011, REQ-013, REQ-028). A steer never overtakes the first prompt, and a steer that fails while
the run ends is delivered afterwards, never dropped. A post-step inspection that breaks fails the step with
its ledger line; the claim is held until the step is fully finished. Exception diagnostics are redacted."""

import logging

from hr_steps import Background, make_spec, wait_for

from harnessrunner import backstop, fallback, process
from harnessrunner.api import Runner
from harnessrunner.store import Claim, SessionStore

CANARY = "sk-ant-api03-" + "Q" * 40


def test_a_steer_sent_before_the_first_prompt_is_written_comes_after_it(fake_bin, tmp_path, monkeypatch):
    fake_bin.install("claude", runs=[{"fold": True}])
    runner, real = Runner(), process.Run.feed
    steers = []

    def feed(run, first):
        steers.append(Background(runner.send, "t-step", "STEER", "steer"))
        steers[0].thread.join(1)  # unblocked, a steer would be written now, before the prompt
        return real(run, first)

    monkeypatch.setattr(process.Run, "feed", feed)

    result = runner.run_step(make_spec(tmp_path))

    steers[0].join(10)
    lines = [record["stdin"] for record in fake_bin.stdin("claude")]
    assert "Reply with OK" in lines[0] and any("STEER" in line for line in lines[1:]), lines
    assert result.exit_status == 0, result.reply


def test_a_steer_whose_write_fails_while_the_run_ends_is_delivered_by_a_resume(fake_bin, tmp_path, monkeypatch):
    fake_bin.install("claude", runs=[{"silent": 1}, {}])
    runner, real, failed = Runner(), process.Run.write, []

    def write(run, line):
        if "STEER" not in line or failed:  # only the live steer fails; its resume delivers it
            return real(run, line)
        failed.append(line)
        wait_for(lambda: runner._active.get("t-step") is None or runner._active["t-step"].run is None, 3)
        return False  # the run ended under the write

    monkeypatch.setattr(process.Run, "write", write)
    bg = Background(runner.run_step, make_spec(tmp_path))
    assert wait_for(lambda: fake_bin.runs("claude"))
    assert wait_for(lambda: runner._active.get("t-step") and runner._active["t-step"].run is not None)

    steer = Background(runner.send, "t-step", "STEER", "steer")

    result = bg.join(30)
    try:
        steer.join(10)
    except ValueError as exc:  # told, not lost
        assert "t-step" in str(exc)
        return
    runs = fake_bin.runs("claude")
    assert len(runs) == 2 and any("STEER" in r["stdin"] for r in fake_bin.stdin("claude")), runs
    assert result.exit_status == 0, result.reply


def test_a_post_step_inspection_that_breaks_fails_the_step_with_its_ledger_line(fake_bin, tmp_path, monkeypatch,
                                                                                isolated_home):
    fake_bin.install("claude")

    def broken(snap):
        raise RuntimeError("backstop bug")

    monkeypatch.setattr(backstop, "violations", broken)

    result = Runner().run_step(make_spec(tmp_path, task_id="t-post"))

    ledger = (isolated_home / ".hermes" / "harness" / "ledger.jsonl").read_text().splitlines()
    assert result.exit_status != 0 and "backstop bug" in result.reply
    assert len([line for line in ledger if '"t-post"' in line]) == 1
    assert SessionStore().load("t-post")["state"] == "failed"


def test_the_claim_is_held_until_the_step_is_fully_finished(fake_bin, tmp_path, monkeypatch):
    fake_bin.install("claude")
    runner, seen = Runner(), []
    real = runner.progress.finish

    def finish(step, result, duration):
        try:
            Claim(step.task_id).release()
            seen.append("claimed by another")
        except ValueError:
            seen.append("held")
        real(step, result, duration)

    monkeypatch.setattr(runner.progress, "finish", finish)

    runner.run_step(make_spec(tmp_path))

    assert seen == ["held"]
    Claim("t-step").release()  # free once the step is done


def test_an_exception_in_a_step_is_logged_redacted(fake_bin, tmp_path, monkeypatch, caplog, isolated_home):
    fake_bin.install("claude")

    def broken(*args, **kwargs):
        raise RuntimeError("profile line: token: %s" % CANARY)

    monkeypatch.setattr(fallback, "route", broken)
    caplog.set_level(logging.DEBUG)

    result = Runner().run_step(make_spec(tmp_path, task_id="t-canary"))

    ledger = (isolated_home / ".hermes" / "harness" / "ledger.jsonl").read_text()
    assert result.exit_status != 0 and "harness step" in caplog.text
    assert CANARY not in caplog.text and CANARY not in result.reply and CANARY not in ledger
