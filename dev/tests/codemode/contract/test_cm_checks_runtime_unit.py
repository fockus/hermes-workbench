"""Unit tests of the pure checks REQ-011..REQ-019, REQ-032 and REQ-034: each ACCEPTS a conforming
observation and REJECTS every violating one with its own ``REQ-NNN violated:`` line."""

from __future__ import annotations

import json

import cm_checks_runtime as runtime
import pytest
from cm_contract_support import parse_output
from cm_fixtures import err, out, run_cases

SPILL = "/h/cache/recall-spill/cm-s15/"


def _spilled(result_json: str, logs: str, paths: list) -> dict:
    body = {"result_json": result_json, "logs": logs, "metrics": "calls=0 duration=900ms", "error": None,
            "spill_paths": paths}
    return parse_output(json.dumps(body))


def _req_015() -> dict:
    paths = [SPILL + "result.txt", SPILL + "logs.txt"]
    return {"out": _spilled('{"first": "HEADMARK-15", "k0": "vv" ... "last": "TAILMARK-15"}',
                            "LOGHEAD-15 line 0\n... cut ...\nline 2999 LOGTAIL-15", paths),
            "result_marks": ("HEADMARK-15", "TAILMARK-15", "MIDMARK-15"),
            "log_marks": ("LOGHEAD-15", "LOGTAIL-15", "LOGMID-15"), "session_dir": SPILL, "written_paths": paths,
            "files": [{"path": paths[0], "mode": 0o600, "text": "HEADMARK-15 MIDMARK-15 TAILMARK-15"},
                      {"path": paths[1], "mode": 0o600, "text": "LOGHEAD-15 LOGMID-15 LOGTAIL-15"}]}


GOOD = {
    "REQ-011": lambda: {"out": out([1] * 22), "order_ok": True, "peak": 8, "cap": 8, "patch_intervals": [(0.0, 1.0), (1.0, 2.0)]},
    "REQ-012": lambda: {"out": out([True, 2, 2]), "executed": ["cm_tf", "cm_plain", "cm_plain"],
                        "hooked": [("cm_tf", "S"), ("cm_plain", "S"), ("cm_plain", "S")], "session": "S",
                        "transformed_seen": True},
    "REQ-013": lambda: {"out": err("write_file was denied: cm-denied"), "deny_text": "cm-denied", "write_executed": False},
    "REQ-014": lambda: {"ok": out({"a": 1}, logs="hello-14\n"),
                        "fail": err("line 2: tools.cm_fail failed: boom-7781 (started: cm_echo, cm_fail)"),
                        "ok_expected": {"a": 1}, "ok_print": "hello-14", "fail_line": 2,
                        "fail_names": ["cm_echo", "cm_fail"], "tool_error": "boom-7781"},
    "REQ-015": _req_015,
    "REQ-016": lambda: {"out": out(5), "expected": 5, "markers": ["RAWMARK-16-0", "RAWMARK-16-1"], "side_texts": []},
    "REQ-017": lambda: {"first": out(1), "second": out("42"), "other_session": err("NameError: cm_kept_x"),
                        "renew": [out(1), out(1), err("started a fresh REPL (suspension budget used); NameError: cm_budget_v")],
                        "var": "cm_kept_x", "budget_var": "cm_budget_v"},
    "REQ-032": lambda: {"token": "ghp_SECRET", "marker": "CTXMARK-32",
                        "outs": [out({"token": "***", "note": "CTXMARK-32"}), out(1, logs="CTXMARK-32 ***"),
                                 err("ValueError: CTXMARK-32 ***")], "spill_texts": ["CTXMARK-32 ***"]},
    "REQ-018": lambda: {"lowered_time": {"out": err("time limit of 1 s exceeded"), "elapsed": 1.4}, "tool_wait": out(2),
                        "calls_pragma": {"out": err("call limit 5 reached"), "executed": 5}, "default_calls": 100,
                        "memory": err("MemoryError: memory limit 256 MiB exceeded"),
                        "concurrent": {"first": out(7), "second_ran": True, "third_overlapped": False,
                                       "stateless": err("NameError: cm_var is not defined")}, "var": "cm_var"},
    "REQ-019": lambda: {"calls": {"out": err("call limit: 100 calls ran; split the task"), "executed": 100},
                        "loop": err("time limit exceeded; split the work into smaller scripts")},
    "REQ-034": lambda: {"human": err("the user refused tools.terminal, so the whole script was stopped: ask the user"
                                     " what to do next before going on (BLOCKED: User denied)"),
                        "hooked": out("after"), "commands": ["echo 1", "rm -rf b", "echo 3"],
                        "ran": ["echo 1", "rm -rf b"], "hooked_ran": False},
}


def _set(path: list, val):
    def change(obs):
        node = obs
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = val
    return change


BAD = [
    ("REQ-011", "over the cap", _set(["peak"], 9)),
    ("REQ-011", "serial", _set(["peak"], 1)),
    ("REQ-011", "patches overlap", _set(["patch_intervals"], [(0.0, 1.0), (0.5, 1.5)])),
    ("REQ-011", "order lost", _set(["order_ok"], False)),
    ("REQ-011", "patch missing", _set(["patch_intervals"], [(0.0, 1.0)])),
    ("REQ-012", "hook skipped", _set(["hooked"], [("cm_tf", "S"), ("cm_plain", "S")])),
    ("REQ-012", "wrong session", _set(["hooked"], [("cm_tf", "X"), ("cm_plain", "X"), ("cm_plain", "X")])),
    ("REQ-012", "no transform", _set(["transformed_seen"], False)),
    ("REQ-012", "nothing ran", _set(["executed"], [])),
    ("REQ-013", "denial lost", _set(["out"], out("after"))),
    ("REQ-013", "wait counted", _set(["out"], err("cm-denied; script time limit exceeded"))),
    ("REQ-013", "write ran", _set(["write_executed"], True)),
    ("REQ-014", "not a ScriptResult", _set(["ok"], parse_output("plain text"))),
    ("REQ-014", "metrics over lines", _set(["ok", "metrics"], "calls=0\nduration=1ms")),
    ("REQ-014", "print lost", _set(["ok", "logs"], "")),
    ("REQ-014", "no line", _set(["fail"], err("cm_fail failed: boom-7781 (started: cm_echo, cm_fail)"))),
    ("REQ-014", "started calls missing", _set(["fail"], err("line 2: boom-7781"))),
    ("REQ-014", "tool error missing", _set(["fail"], err("line 2: failed (started: cm_echo, cm_fail)"))),
    ("REQ-015", "result over cap", _set(["out", "result_json"], "HEADMARK-15 " + "v" * 60000 + " TAILMARK-15")),
    ("REQ-015", "middle kept", _set(["out", "result_json"], "HEADMARK-15 MIDMARK-15 TAILMARK-15")),
    ("REQ-015", "log tail lost", _set(["out", "logs"], "LOGHEAD-15 only")),
    ("REQ-015", "path not in result", _set(["out", "spill_paths"], [SPILL + "other.txt"])),
    ("REQ-015", "file not 0600", _set(["files", 0, "mode"], 0o644)),
    ("REQ-015", "outside session folder", _set(["files", 0, "path"], "/tmp/cm/result.txt")),
    ("REQ-015", "full text missing", _set(["files", 0, "text"], "HEADMARK-15")),
    ("REQ-015", "own spill folder", _set(["written_paths"], [])),
    ("REQ-016", "raw result in context", _set(["out"], out(5, extra=" RAWMARK-16-0"))),
    ("REQ-016", "raw result injected", _set(["side_texts"], ["RAWMARK-16-1 zzz"])),
    ("REQ-016", "wrong result", _set(["out"], out(4))),
    ("REQ-017", "state lost", _set(["second"], err("NameError: f"))),
    ("REQ-017", "sessions share a REPL", _set(["other_session"], out(41))),
    ("REQ-017", "no renewal warning", _set(["renew"], [out(1), out(1), out(1)])),
    ("REQ-017", "warned but kept state", _set(["renew"], [out(1), out(1, logs="fresh REPL started")])),
    ("REQ-032", "secret in output", _set(["outs", 0], out({"token": "ghp_SECRET", "note": "CTXMARK-32"}))),
    ("REQ-032", "secret in spill", _set(["spill_texts"], ["ghp_SECRET"])),
    ("REQ-032", "output dropped", _set(["outs", 2], err("ValueError: <redacted>"))),
    ("REQ-018", "pragma ignored", _set(["lowered_time", "elapsed"], 30.0)),
    ("REQ-018", "tool wait counted", _set(["tool_wait"], err("time limit exceeded"))),
    ("REQ-018", "call pragma ignored", _set(["calls_pragma", "executed"], 10)),
    ("REQ-018", "default call limit", _set(["default_calls"], 150)),
    ("REQ-018", "memory unbounded", _set(["memory"], out(314572800))),
    ("REQ-018", "first lost session", _set(["concurrent", "first"], err("NameError: cm_var"))),
    ("REQ-018", "second refused", _set(["concurrent", "second_ran"], False)),
    ("REQ-018", "second saw session", _set(["concurrent", "stateless"], out(7))),
    ("REQ-018", "third ran", _set(["concurrent", "third_overlapped"], True)),
    ("REQ-019", "no stop at 100", _set(["calls", "executed"], 150)),
    ("REQ-019", "no split suggestion", _set(["calls", "out"], err("call limit: 100 calls ran"))),
    ("REQ-019", "loop not stopped", _set(["loop"], out(None))),
    ("REQ-034", "script went on", _set(["human"], out(["echo 1", "caught", "echo 3"]))),
    ("REQ-034", "no ask-the-user message", _set(["human"], err("tools.terminal refused: BLOCKED: User denied"))),
    ("REQ-034", "later call started", _set(["ran"], ["echo 1", "rm -rf b", "echo 3"])),
    ("REQ-034", "hook block stopped the script", _set(["hooked"], err("the user refused tools.cm_hooked"))),
    ("REQ-034", "hooked call ran", _set(["hooked_ran"], True)),
]


def _check(req: str):
    return getattr(runtime, "check_req_%s" % req[4:])


@pytest.mark.parametrize("req", sorted(GOOD))
def test_check_conforming_observation_accepted(req):
    assert _check(req)(GOOD[req]()) == []


@pytest.mark.parametrize(("req", "label", "change"), BAD, ids=["%s-%s" % (r, lbl) for r, lbl, _ in BAD])
def test_check_violating_observation_rejected(req, label, change):
    run_cases(_check(req), req, GOOD[req], change)


def test_every_runtime_check_has_both_halves():
    checks = {"REQ-%s" % n[10:] for n in dir(runtime) if n.startswith("check_req_")}
    assert checks == set(GOOD) == {r for r, _, _ in BAD}
