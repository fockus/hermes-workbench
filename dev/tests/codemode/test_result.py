"""Result shaping, spill and redaction (spec Task 8; REQ-014, REQ-015, REQ-016, REQ-032).

``shape(outcome, session_id)`` turns the executor's RunOutcome into what the model sees. Spill
files go through the real compaction spill module into the isolated HERMES_HOME; redaction is the
real Hermes ``agent.redact``. One case runs a script end to end (Monty, bridge, registry).
"""

import json
import math
import os
import stat

import pytest

TOKEN = "ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


def tokens(text):
    return math.ceil(len(text or "") / 4)


def shaped(**fields):
    from codemode.repl import RunOutcome
    from codemode.result import shape

    session = fields.pop("session", "cm-r")
    return shape(RunOutcome(**fields), session)


def wire(result):
    """The ScriptResult as the tool returns it to the model."""
    obj = json.loads(result.to_json())
    assert sorted(obj) == ["error", "logs", "metrics", "result_json", "spill_paths"]
    return obj


def big_result():
    out = {"first": "HEADMARK"}
    for i in range(2000):
        out["k%d" % i] = "MIDMARK" if i == 1000 else "v" * 1000
    out["last"] = "TAILMARK"
    return out


def big_log():
    lines = ["log line %d %s %s" % (i, {0: "LOGHEAD", 2000: "LOGMID", 3999: "LOGTAIL"}.get(i, ""), "w" * 10)
             for i in range(4000)]
    return "\n".join(lines) + "\n"


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_success_returns_the_result_json_print_output_and_one_metrics_line(hermes):
    result = shaped(value={"a": 1}, logs="hello-14\n", calls=["tools.cm_echo", "tools.cm_echo"], seconds=0.5,
                    warnings=["the session REPL used its budget: a fresh REPL replaced the session REPL"])

    obj = wire(result)

    assert json.loads(obj["result_json"]) == {"a": 1} and obj["error"] is None
    assert "hello-14" in obj["logs"] and "fresh REPL" in obj["logs"]
    assert "\n" not in obj["metrics"].strip() and "2" in obj["metrics"]
    assert obj["spill_paths"] == []


def test_failure_carries_the_diagnostic_the_started_calls_and_the_tool_error_text(hermes):
    diagnostic = ('Traceback (most recent call last):\n  File "main.py", line 2, in <module>\n'
                  "RuntimeError: tools.cm_fail failed: Error executing cm_fail: boom-7781")

    obj = wire(shaped(error=diagnostic, calls=["tools.cm_echo", "tools.cm_fail"]))

    assert obj["result_json"] is None
    assert "line 2" in obj["error"] and "boom-7781" in obj["error"]
    assert "tools.cm_echo" in obj["error"] and "tools.cm_fail" in obj["error"]
    assert "\n" not in obj["metrics"].strip()


def test_a_two_megabyte_result_keeps_head_and_tail_and_spills_the_whole_text_0600(hermes):
    from compaction.plugin import spill

    obj = wire(shaped(value=big_result(), session="cm-r15"))

    kept = obj["result_json"]
    assert tokens(kept) <= 10500
    assert "HEADMARK" in kept and "TAILMARK" in kept and "MIDMARK" not in kept
    (path,) = obj["spill_paths"]
    assert path in kept and path.startswith(str(spill.spill_root() / "cm-r15") + os.sep)
    assert mode(path) == 0o600 and "MIDMARK" in open(path).read()


def test_a_30000_token_log_keeps_head_and_tail_and_spills_the_whole_log(hermes):
    log = big_log() * 2
    assert tokens(log) > 30000

    obj = wire(shaped(value=1, logs=log, session="cm-r15l"))

    assert tokens(obj["logs"]) <= 2100
    assert "LOGHEAD" in obj["logs"] and "LOGTAIL" in obj["logs"] and "LOGMID" not in obj["logs"]
    (path,) = obj["spill_paths"]
    assert path in obj["logs"] and mode(path) == 0o600 and open(path).read() == log


def test_a_token_is_masked_in_result_log_error_and_spill_file(hermes):
    from codemode.result import shape
    from codemode.repl import RunOutcome

    large = {"head": "CTXMARK " + TOKEN, **{"k%d" % i: "q" * 100 for i in range(3000)}, "tail": TOKEN}
    outs = [shape(RunOutcome(value={"token": TOKEN, "note": "CTXMARK"}), "cm-r32"),
            shape(RunOutcome(value=1, logs="CTXMARK " + TOKEN + "\n"), "cm-r32"),
            shape(RunOutcome(error="ValueError: CTXMARK " + TOKEN, calls=["tools.cm_secret_api"]), "cm-r32"),
            shape(RunOutcome(value=large), "cm-r32")]

    texts = [out.to_json() for out in outs]
    spilled = [open(p).read() for out in outs for p in out.spill_paths]
    assert all("CTXMARK" in text for text in texts)
    assert not any(TOKEN in text for text in texts + spilled)
    assert len(spilled) == 1 and "q" * 100 in spilled[0]


def test_without_the_compaction_spill_overflow_is_cut_with_a_note(hermes, monkeypatch):
    from codemode import spill_link

    monkeypatch.setattr(spill_link, "compaction_spill", lambda: None)

    obj = wire(shaped(value=big_result(), session="cm-r-nospill"))

    assert obj["spill_paths"] == [] and tokens(obj["result_json"]) <= 10500
    assert "HEADMARK" in obj["result_json"] and "TAILMARK" in obj["result_json"]
    assert "not saved" in obj["result_json"]


def test_raw_nested_results_never_reach_the_shaped_output(monty, fake_tools, isolated_home):
    from codemode import executor as ex
    from codemode import sdk
    from codemode.bridge import Bridge
    from codemode.result import shape
    from tools.registry import registry

    fake_tools.add("cm_r_big", lambda a: {"content": "RAWMARK-%s %s" % (a.get("i"), "z" * 20000)},
                   {"i": {"type": "integer"}}, ["i"])
    runner = ex.Executor(monty.binary, lambda: sdk.build_sdk(registry.get_all_entries(), {}, {}))
    try:
        code = "c = 0\nfor i in range(5):\n    r = await tools.cm_r_big(i=i)\n    c = c + len(r['content'])\nc"
        out = shape(runner.run("cm-r16", code, Bridge("cm-r16")), "cm-r16")
    finally:
        runner.close()

    text = out.to_json()
    assert out.error is None and json.loads(out.result_json) == 5 * (len("RAWMARK-0 ") + 20000)
    assert "RAWMARK" not in text and out.spill_paths == []
    spilled = [os.path.join(d, f) for d, _, files in os.walk(isolated_home) for f in files]
    assert not any("RAWMARK" in open(p, errors="replace").read() for p in spilled)


@pytest.mark.parametrize("value", [None, [1, "x"], "plain"])
def test_any_last_expression_is_returned_as_json(hermes, value):
    obj = wire(shaped(value=value))

    assert json.loads(obj["result_json"]) == value
