"""The checkers' own plumbing: the fake harnesses replay the recorded protocols and record what
they were given, and the reporting helpers mark contract breaches and nothing else."""

import json
import os
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest
from hr_contract_support import Background, Sandbox, reap, report, require, violation


def run(sb, name, argv, stdin=None):
    proc = subprocess.run([str(sb.bin / name), *argv], input=stdin, capture_output=True, text=True,
                          cwd=sb.cwd, timeout=30)
    return proc, [json.loads(line) for line in proc.stdout.splitlines() if line.startswith("{")]


def test_fake_claude_replays_stream_and_records_argv_env(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    proc, events = run(sb, "claude", ["-p", "--output-format", "stream-json", "--model", "m-1", "hello"])
    assert proc.returncode == 0
    assert [e["type"] for e in events] == ["system", "assistant", "result"]
    assert events[-1]["session_id"] == events[0]["session_id"]
    call = sb.calls("claude")[0]
    assert call["argv"][-1] == "hello" and call["env"]["HOME"] == str(sb.home)


def test_fake_claude_stream_input_turns_and_resume_keep_session(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    msg = json.dumps({"type": "user", "message": {"role": "user", "content": "go"}}) + "\n"
    proc, events = run(sb, "claude", ["-p", "--input-format", "stream-json", "--output-format", "stream-json",
                                      "--resume", "s-1"], stdin=msg + msg.replace("go", "steer-x"))
    results = [e for e in events if e["type"] == "result"]
    assert [r["result"] for r in results] == ["OK", "STEERED"] and {r["session_id"] for r in results} == {"s-1"}
    assert any("steer-x" in r.get("stdin", "") for r in sb.log("claude"))


def test_fake_claude_auth_status_and_usage_limit(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.configure("claude", auth="apiKey", runs=[{"error": "usage_limit", "resets_at": 123}])
    assert json.loads(run(sb, "claude", ["auth", "status"])[0].stdout)["authMethod"] == "apiKey"
    proc, events = run(sb, "claude", ["-p", "--output-format", "stream-json", "x"])
    assert proc.returncode == 1
    assert events[1]["rate_limit_info"] == {"status": "rejected", "resetsAt": 123, "rateLimitType": "five_hour"}
    assert events[-1]["is_error"] and "hit your 5-hour limit" in events[-1]["result"]


def test_fake_codex_resume_keeps_thread_and_reads_schema_file(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    schema = tmp_path / "s.json"
    schema.write_text('{"type": "object"}')
    proc, events = run(sb, "codex", ["exec", "resume", "--json", "t-9", "more", "--output-schema", str(schema)])
    assert events[0] == {"type": "thread.started", "thread_id": "t-9"} and events[-1]["type"] == "turn.completed"
    assert sb.calls("codex")[0]["--output-schema"] == '{"type": "object"}'
    assert "ChatGPT" in run(sb, "codex", ["login", "status"])[0].stderr


def test_fake_codex_rate_limit_fails_turn(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.configure("codex", runs=[{"error": "rate_limit"}, {}])
    first = run(sb, "codex", ["exec", "--json", "x"])
    second = run(sb, "codex", ["exec", "--json", "x"])
    assert first[0].returncode == 1 and "429" in first[1][-1]["error"]["message"]
    assert second[0].returncode == 0


def test_fake_pi_rpc_prompt_and_steer(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    cmds = "".join(json.dumps(c) + "\n" for c in ({"id": "1", "type": "prompt", "message": "go"},
                                                   {"id": "2", "type": "steer", "message": "steer-p"}))
    proc, events = run(sb, "pi", ["--mode", "rpc", "--session-id", "p-1"], stdin=cmds)
    assert events[0]["id"] == "p-1"
    assert [e["message"]["content"][0]["text"] for e in events if e["type"] == "turn_end"] == ["OK", "STEERED"]


def test_fake_render_prints_agent_and_host(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    out = subprocess.run([str(sb.skills / "scripts" / "mb-agent-render.py"), str(sb.skills / "agents" /
                          "mb-reviewer.md"), "--skill-dir", str(sb.skills), "--host", "codex"],
                         capture_output=True, text=True).stdout
    assert out.strip() == "RENDERED-AGENT mb-reviewer host=codex"


def test_fake_records_stdin_on_arrival_not_after_the_turn(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.configure("claude", runs=[{"hang": 3}])
    proc = subprocess.Popen([str(sb.bin / "claude"), "-p", "--input-format", "stream-json"], stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL, text=True, cwd=sb.cwd)
    proc.stdin.write(json.dumps({"type": "user", "message": {"content": "a"}}) + "\n")
    proc.stdin.write(json.dumps({"type": "user", "message": {"content": "b-early"}}) + "\n")
    proc.stdin.flush()
    sent = time.time()
    time.sleep(1)
    proc.stdin.close()
    proc.wait(15)
    early = [r["t"] for r in sb.log("claude") if "b-early" in r.get("stdin", "")]
    assert early and early[0] - sent < 1


def test_sandbox_keeps_real_home_and_clis_out_of_reach(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    assert os.environ["HOME"] == str(sb.home) and os.environ["HERMES_HOME"] == str(sb.hermes_home)
    for name in ("claude", "codex", "pi"):
        assert shutil.which(name) == str(sb.bin / name)


def test_report_marks_each_breach_at_column_zero_and_passes_when_clean():
    report([])
    with pytest.raises(pytest.fail.Exception) as err:
        report([violation("REQ-001", "a"), violation("REQ-002", "b")])
    assert str(err.value).splitlines() == ["CONTRACT VIOLATION REQ-001: a", "CONTRACT VIOLATION REQ-002: b"]


def test_require_marks_a_missing_product_module():
    with pytest.raises(pytest.fail.Exception, match="^CONTRACT VIOLATION REQ-001: harnessrunner.zz_absent"):
        require("harnessrunner.zz_absent", "REQ-001")


def test_require_reraises_a_foreign_import_error_unmarked():
    with pytest.raises(ImportError) as err:
        require("hr_contract_zz_not_a_product_module", "REQ-001")
    assert "CONTRACT VIOLATION" not in str(err.value)


def test_reap_waits_for_every_background_step_before_the_sandbox_is_torn_down():
    finished = []
    Background(lambda: (time.sleep(0.5), finished.append(True)))

    reap(SimpleNamespace(log=lambda name: []))

    assert finished == [True]  # nothing it writes can land in the home the teardown restores
