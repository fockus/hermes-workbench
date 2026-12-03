"""Harness tools and doctor (Task 13; REQ-020, REQ-027): harness_list, harness_read, harness_send,
harness_stop and harness_resume act on the steps of this process; `hermes harness doctor` checks every
profile, login and Memory Bank install and prints one fix command per failure, writing nothing."""

import argparse
import contextlib
import io
import json
import threading
from pathlib import Path

import pytest
from hr_fakes import FIXTURES
from hr_steps import NODE, Background, FakeClock, make_spec, needs_node, unknown_error_stream, wait_for

from harnessrunner import guard, tools
from harnessrunner.runner import Runner

CLAUDE_RESET = 1795240800  # resetsAt of the recorded rate_limit_event in claude/usage_limit.jsonl
LOST_FLAGS = {"codex": "Usage: codex\n", "codex_exec": "Usage: codex exec\n",
              "codex_exec_resume": "Usage: codex exec resume\n"}


def call(name: str, **args) -> dict | list:
    return json.loads(dict((n, h) for n, _, h in tools.TOOLS)[name](args))


def long_stream(tmp_path: Path, lines: int) -> str:
    """The recorded Claude stream with `lines` progress messages before a reply `TAIL-END` (a `stream` value)."""
    init, assistant, *rest = (FIXTURES / "streams" / "claude" / "normal.jsonl").read_text().splitlines()
    body = [assistant.replace('"text":"OK"', '"text":"progress %d %s"' % (i, "x" * 200)) for i in range(lines)]
    tail = [line.replace('"OK"', '"TAIL-END"') for line in (assistant, *rest)]
    target = tmp_path / "long.jsonl"
    target.write_text("\n".join([init, *body, *tail]) + "\n")
    return str(target.with_suffix(""))


def doctor() -> tuple[list[str], int]:
    parser = argparse.ArgumentParser(prog="hermes harness")
    tools.setup_cli(parser)
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = tools.cli(parser.parse_args(["doctor"]))
    return out.getvalue().splitlines(), code


def pi_ready(isolated_home: Path, fake_bin, **config) -> None:
    (isolated_home / ".hermes" / "harness").mkdir(parents=True, exist_ok=True)
    (isolated_home / ".hermes" / "harness" / "pi.yaml").write_text("paid_api_allowlist: [deepseek]\n")
    fake_bin.install("pi", node=NODE or "node", **config)


def test_tools_registered_with_schemas_named_like_the_tools():
    names = [name for name, _, _ in tools.TOOLS]

    assert names == ["harness_list", "harness_read", "harness_send", "harness_stop", "harness_resume"]
    assert all(schema["name"] == name and schema["parameters"]["type"] == "object" for name, schema, _ in tools.TOOLS)


def test_tools_list_shows_running_paused_and_failed_steps(tmp_path, fake_bin):
    fake_bin.install("claude", runs=[{"hang": 30}, {"stream": "usage_limit", "exit": 1}])
    fake_bin.install("codex", stream=unknown_error_stream(tmp_path), exit=1)
    gate, clock = threading.Event(), FakeClock(CLAUDE_RESET - 600)
    runner = Runner(clock=clock.clock, sleep=lambda s: gate.wait(0.05))
    runner.run_step(make_spec(tmp_path, task_id="t-failed", harness="codex"))
    running = Background(runner.run_step, make_spec(tmp_path, task_id="t-running"))
    wait_for(lambda: len(fake_bin.runs("claude")) == 1)
    paused = Background(runner.run_step, make_spec(tmp_path, task_id="t-paused"))
    wait_for(lambda: any(s["task_id"] == "t-paused" and s["state"] == "paused" for s in call("harness_list")))

    steps = {s["task_id"]: s for s in call("harness_list")}

    assert {t: (s["state"], s["live"]) for t, s in steps.items()} == {
        "t-running": ("running", True), "t-paused": ("paused", True), "t-failed": ("failed", False)}
    assert steps["t-paused"]["resumes_at"] == CLAUDE_RESET + 60 and steps["t-failed"]["harness"] == "codex"
    for task, bg in (("t-running", running), ("t-paused", paused)):
        call("harness_stop", task_id=task)
        assert bg.join(15).exit_status == 143


def test_tools_read_returns_a_bounded_tail_of_the_stream(tmp_path, fake_bin):
    fake_bin.install("claude", stream=long_stream(tmp_path, 2000))
    Runner().run_step(make_spec(tmp_path, task_id="t-long"))

    full, small, capped = call("harness_read", task_id="t-long"), call("harness_read", task_id="t-long",
                                                                       max_chars=500), call(
        "harness_read", task_id="t-long", max_chars=10 ** 9)

    assert full["truncated"] and len(full["text"]) <= tools.READ_DEFAULT and "TAIL-END" in full["text"]
    assert "progress 0 " not in full["text"]
    assert len(small["text"]) <= 500 and "TAIL-END" in small["text"]
    assert len(capped["text"]) <= tools.READ_MAX


def test_tools_send_steers_a_live_claude_step(tmp_path, fake_bin):
    fake_bin.install("claude", runs=[{"hang": 2}])
    runner = Runner()
    bg = Background(runner.run_step, make_spec(tmp_path, task_id="t-steer"))
    wait_for(lambda: fake_bin.stdin("claude"))

    sent = call("harness_send", task_id="t-steer", text="tool-steer", mode="steer")

    assert sent == {"task_id": "t-steer", "mode": "steer", "sent": True}
    assert wait_for(lambda: any("tool-steer" in r["stdin"] for r in fake_bin.stdin("claude")), 5)
    assert bg.join(20).exit_status == 0


def test_tools_send_queues_for_codex_and_delivers_through_resume(tmp_path, fake_bin):
    fake_bin.install("codex", runs=[{"hang": 2}, {"stream": "resume_steer"}])
    bg = Background(Runner().run_step, make_spec(tmp_path, task_id="t-queue", harness="codex"))
    wait_for(lambda: fake_bin.runs("codex"))

    call("harness_send", task_id="t-queue", text="tool-queued", mode="queue")

    assert bg.join(20).exit_status == 0
    second = fake_bin.runs("codex")[1]["argv"]
    assert second[:2] == ["exec", "resume"] and second[-1] == "tool-queued"


def test_tools_resume_continues_a_failed_step_in_its_session(tmp_path, fake_bin):
    fake_bin.install("codex", runs=[{"stream": unknown_error_stream(tmp_path), "exit": 1}, {}])
    failed = Runner().run_step(make_spec(tmp_path, task_id="t-again", harness="codex"))

    resumed = call("harness_resume", task_id="t-again")

    argv = fake_bin.runs("codex")[1]["argv"]
    assert failed.exit_status != 0 and resumed["exit_status"] == 0 and resumed["reply"] == "OK"
    assert argv[:3] == ["exec", "resume", failed.session_id]


def test_tools_unknown_step_and_bad_arguments_give_errors(fake_bin):
    assert "error" in call("harness_send", task_id="t-none", text="x", mode="steer")
    assert "error" in call("harness_send", task_id="t-none", text="x", mode="shout")
    assert "error" in call("harness_read", task_id="t-none")
    assert "error" in call("harness_stop", task_id="t-none")
    assert "error" in call("harness_resume")


def test_doctor_prints_one_fix_line_per_broken_harness(fake_bin, isolated_home):
    fake_bin.install("claude", auth={"loggedIn": True, "authMethod": "apiKey"})
    fake_bin.install("codex", help=LOST_FLAGS)
    pi_ready(isolated_home, fake_bin)
    (isolated_home / ".pi/agent/skills/memory-bank").unlink()

    lines, code = doctor()

    fixes = [line.lower() for line in lines if "fix:" in line]
    assert code == 1 and len(fixes) == 3
    assert [h for h in ("claude", "codex", "pi") if sum(line.startswith(h) for line in fixes) == 1] == \
        ["claude", "codex", "pi"]
    assert any("claude auth login" in f for f in fixes)
    assert any(f.startswith("codex") and ("upgrade" in f or "install" in f) for f in fixes)
    assert any("install.sh --clients pi" in f for f in fixes)


@needs_node
def test_doctor_healthy_harnesses_print_no_fix(fake_bin, isolated_home):
    fake_bin.install("claude")
    fake_bin.install("codex")
    pi_ready(isolated_home, fake_bin)

    lines, code = doctor()

    assert code == 0 and not [line for line in lines if "fix:" in line]
    assert [line for line in lines if line.endswith(": ok")] == ["claude-code: ok", "codex: ok", "pi: ok"]


def test_doctor_pi_older_than_1_5_0_prints_an_upgrade_fix(fake_bin, isolated_home):
    fake_bin.install("claude")
    fake_bin.install("codex")
    pi_ready(isolated_home, fake_bin, version="1.4.9")

    lines, code = doctor()

    fixes = [line for line in lines if "fix:" in line]
    assert code == 1 and len(fixes) == 1
    assert fixes[0].startswith("pi:") and "1.4.9" in fixes[0] and "1.5.0" in fixes[0] and "upgrade" in fixes[0]


@pytest.mark.parametrize("config", [{"version": "1.5.0-rc.1"}, {"version": "1.5.0", "version_rc": 1}],
                         ids=["prerelease", "version-exit-1"])
def test_doctor_pi_prerelease_or_a_failing_version_command_prints_an_upgrade_fix(fake_bin, isolated_home, config):
    fake_bin.install("claude")
    fake_bin.install("codex")
    pi_ready(isolated_home, fake_bin, **config)

    lines, code = doctor()

    fixes = [line for line in lines if "fix:" in line]
    assert code == 1 and len(fixes) == 1 and fixes[0].startswith("pi:") and "upgrade" in fixes[0]


@needs_node
def test_doctor_pi_guard_extension_loads_in_pi_or_prints_a_fix(fake_bin, isolated_home, tmp_path, monkeypatch):
    fake_bin.install("claude")
    fake_bin.install("codex")
    pi_ready(isolated_home, fake_bin)
    broken = tmp_path / "pi-guard.ts"
    broken.write_text("export default function (pi) { throw new Error('guard broke'); }\n")

    real = str(guard.PI_GUARD)
    _, healthy = doctor()
    monkeypatch.setattr(guard, "PI_GUARD", broken)
    lines, code = doctor()

    probes = [r["argv"] for r in fake_bin.log("pi") if "--extension" in r["argv"] and "--help" in r["argv"]]
    assert healthy == 0 and probes and probes[0][probes[0].index("--extension") + 1] == real
    fixes = [line for line in lines if "fix:" in line]
    assert code == 1 and len(fixes) == 1 and fixes[0].startswith("pi:")
    assert "guard" in fixes[0] and "guard broke" in fixes[0] and str(broken) in fixes[0]


def test_doctor_missing_binary_and_pi_without_provider(fake_bin):
    fake_bin.install("claude")
    fake_bin.install("pi")

    lines, _ = doctor()

    fixes = [line for line in lines if "fix:" in line]
    assert len([f for f in fixes if f.startswith("codex")]) == 1 and "install" in fixes[0].lower()
    assert any(f.startswith("pi") and "paid_api_allowlist" in f for f in fixes)


def test_doctor_writes_nothing_under_hermes_home(fake_bin, isolated_home):
    fake_bin.install("claude")
    fake_bin.install("codex", help=LOST_FLAGS)
    before = sorted(p for p in (isolated_home / ".hermes").rglob("*"))

    doctor()

    assert sorted(p for p in (isolated_home / ".hermes").rglob("*")) == before
