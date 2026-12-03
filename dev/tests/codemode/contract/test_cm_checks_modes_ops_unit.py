"""Unit tests of the pure checks REQ-020..REQ-031, REQ-035 and REQ-036: each ACCEPTS a conforming
observation and REJECTS every violating one with its own ``REQ-NNN violated:`` line."""

from __future__ import annotations

import cm_checks_modes as modes
import cm_checks_ops as ops
import pytest
from cm_fixtures import err, out, run_cases

PROMPT = ("Use codemode when you need two or more independent calls, any loop, or to filter large output. "
          "Keep single calls direct. Write loops of writes through bulk().")
IDS = ["i%d" % i for i in range(10)]
METRICS = {"accepted_rate": 1.0, "cost_per_accepted": 0.01, "fresh_input_tokens": 1000, "cached_input_tokens": 200,
           "calls": 1, "p50_seconds": 1.2, "p95_seconds": 1.38}


def _expected() -> dict:
    exp = {"accepted_rate": 1.0, "cost_per_accepted": 0.01, "fresh_input_tokens": 1000, "cached_input_tokens": 200,
           "calls": 1, "runs": 3, "seconds": [1.0, 1.2, 1.4]}
    return {"short": {"direct": dict(exp), "on": dict(exp)}}


GOOD = {
    "REQ-020": lambda: {"sections": [PROMPT]},
    "REQ-021": lambda: {"doctor": "codemode doctor\nmode: on\n", "registered": ["codemode"], "registry_before": ["a", "b"],
                        "registry_after": ["a", "b", "c"], "all_tools": ["tools.web_extract"], "deferred_tool": "web_extract",
                        "assembled": ["read_file", "codemode"]},
    "REQ-022": lambda: {"doctor": "mode: on\ntools.tool_search.defer: [web_extract, x_search, image_generate]\n",
                        "defer_expected": ["web_extract", "x_search", "image_generate"], "not_deferred": ["web_search"],
                        "config_before": b"model: {}\n", "config_after": b"model: {}\n", "all_tools": ["tools.web_extract"],
                        "code_tool": "web_extract"},
    "REQ-026": lambda: {"before": "d", "after_mcp": "d", "after_run": "d", "new_tool_out": out(26), "new_tool_expected": 26,
                        "new_tool": "mcp.linear.new_tool", "search": ["mcp.linear.new_tool"]},
    "REQ-023": lambda: {"only_list": ["codemode", "terminal", "clarify"], "base_list": ["read_file", "terminal", "clarify"],
                        "code_names": ["read_file", "search_files", "web_search"], "direct_names": ["terminal", "clarify"]},
    "REQ-024": lambda: {"changed_files": ["model_tools.py"], "after_first": {"m": "1"}, "after_second": {"m": "1"},
                        "backup_found": True, "mismatch_refused": True, "mismatch_unchanged": True, "live_unchanged": True,
                        "cli_has_patch": True},
    "REQ-025": lambda: {"registered": ["codemode"], "doctor": "mode: on", "removed": [],
                        "warnings": "only mode needs the tool-list hook: run `hermes codemode patch`"},
    "REQ-036": lambda: {"target": "read_file", "list_a": ["web_search"], "list_a_again": ["web_search"],
                        "list_b": ["read_file", "web_search"], "catalog_a": ["web_search"], "catalog_b": ["read_file"],
                        "search_a": '{"results": [{"name": "web_search"}]}'},
    "REQ-027": lambda: {"result": {"confirmed": IDS[:5], "verify_failed": ["i5"], "unknown": [], "not_processed": IDS[6:],
                                   "journal": [{"key": "i0", "state": "confirmed"}]},
                        "ids": list(IDS), "changed_id": "i5", "extra_id": "ix", "extra_written": False,
                        "retry_keys": {"i0": "k0", "i1": "k1"}},
    "REQ-028": lambda: {"first": {"confirmed": ["a", "c"], "verify_failed": [], "unknown": ["b"], "not_processed": []},
                        "second": {"confirmed": ["a", "b", "c"], "verify_failed": [], "unknown": [], "not_processed": []},
                        "lost_id": "b", "writes": {"a": 1, "b": 1, "c": 1}},
    "REQ-029": lambda: {"cli_has_eval": True, "tasks": ["t1"],
                        "runs": [("t1", m) for m in ("direct", "on", "on", "direct", "direct", "on")],
                        "report": {"classes": {"short": {"direct": dict(METRICS), "on": dict(METRICS)}}},
                        "expected": _expected()},
    "REQ-030": lambda: {"pass": True, "fail_tokens": False, "fail_accept": False, "fail_short_cost": False},
    "REQ-031": lambda: {"available": True, "available_missing": False, "raised": 150, "other": 100,
                        "fast": {"out": err("time limit of 1 s exceeded"), "elapsed": 1.2}},
    "REQ-035": lambda: {"codemode_toolset": "codemode", "child_toolsets": ["file", "codemode"],
                        "child_defs": ["read_file", "codemode"], "child_out": out(3)},
}


def _set(path: list, val):
    def change(obs):
        node = obs
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = val
    return change


def _move(src: str, dst: str, item: str):
    def change(obs):
        obs["result"][src].remove(item)
        obs["result"][dst].append(item)
    return change


BAD = [
    ("REQ-020", "no section", _set(["sections"], [])),
    ("REQ-020", "bulk rule missing", _set(["sections"], [PROMPT.replace(" Write loops of writes through bulk().", "")])),
    ("REQ-020", "direct rule missing", _set(["sections"], [PROMPT.replace("Keep single calls direct. ", "")])),
    ("REQ-021", "not on by default", _set(["doctor"], "mode: only")),
    ("REQ-021", "codemode missing", _set(["registered"], [])),
    ("REQ-021", "codemode deferred", _set(["assembled"], ["read_file", "tool_search"])),
    ("REQ-021", "declared tool removed", _set(["registry_after"], ["a"])),
    ("REQ-021", "deferred tool unreachable", _set(["all_tools"], [])),
    ("REQ-022", "no defer line", _set(["doctor"], "mode: on\n")),
    ("REQ-022", "direct tool deferred", _set(["doctor"], "tools.tool_search.defer: [web_extract, x_search, image_generate, web_search]")),
    ("REQ-022", "hidden tool not deferred", _set(["doctor"], "tools.tool_search.defer: [web_extract, image_generate]")),
    ("REQ-022", "config written", _set(["config_after"], b"model: {}\ntools: {}\n")),
    ("REQ-022", "code tool not in SDK", _set(["all_tools"], [])),
    ("REQ-026", "description changed", _set(["after_mcp"], "d2")),
    ("REQ-026", "new tool not callable", _set(["new_tool_out"], err("unknown tool mcp.linear.new_tool"))),
    ("REQ-026", "search misses new tool", _set(["search"], [])),
    ("REQ-023", "codemode missing", _set(["only_list"], ["terminal", "clarify"])),
    ("REQ-023", "declared tool shown", _set(["only_list"], ["codemode", "terminal", "clarify", "read_file"])),
    ("REQ-023", "direct tool hidden", _set(["only_list"], ["codemode", "clarify"])),
    ("REQ-024", "nothing patched", _set(["changed_files"], [])),
    ("REQ-024", "not idempotent", _set(["after_second"], {"m": "2"})),
    ("REQ-024", "no backup", _set(["backup_found"], False)),
    ("REQ-024", "version not checked", _set(["mismatch_refused"], False)),
    ("REQ-024", "other version modified", _set(["mismatch_unchanged"], False)),
    ("REQ-024", "live install modified", _set(["live_unchanged"], False)),
    ("REQ-024", "no patch command", _set(["cli_has_patch"], False)),
    ("REQ-025", "stays only", _set(["doctor"], "mode: only")),
    ("REQ-025", "no warning", _set(["warnings"], "only mode is not available")),
    ("REQ-025", "tools hidden", _set(["removed"], ["read_file"])),
    ("REQ-036", "not filtered", _set(["list_a"], ["read_file", "web_search"])),
    ("REQ-036", "catalog not filtered", _set(["catalog_a"], ["read_file"])),
    ("REQ-036", "tool_search not filtered", _set(["search_a"], '{"results": [{"name": "read_file"}]}')),
    ("REQ-036", "list changed mid-session", _set(["list_a_again"], ["read_file", "web_search"])),
    ("REQ-036", "leaked to other session", _set(["list_b"], ["web_search"])),
    ("REQ-027", "not four lists", _set(["result"], {"confirmed": IDS})),
    ("REQ-027", "item twice", _set(["result", "unknown"], ["i1"])),
    ("REQ-027", "batch not stopped", _move("not_processed", "confirmed", "i6")),
    ("REQ-027", "changed item confirmed", _move("verify_failed", "confirmed", "i5")),
    ("REQ-027", "added item processed", _set(["extra_written"], True)),
    ("REQ-027", "one retry key", _set(["retry_keys"], {"i0": "k", "i1": "k"})),
    ("REQ-027", "no journal", _set(["result", "journal"], [])),
    ("REQ-028", "lost response confirmed", _set(["first", "unknown"], [])),
    ("REQ-028", "written twice", _set(["writes", "b"], 2)),
    ("REQ-028", "retry not confirmed", _set(["second", "confirmed"], ["a", "c"])),
    ("REQ-028", "not four lists", _set(["second"], None)),
    ("REQ-029", "no eval command", _set(["cli_has_eval"], False)),
    ("REQ-029", "order not alternated", _set(["runs"], [("t1", m) for m in ("direct", "on") * 3])),
    ("REQ-029", "runs missing", _set(["runs"], [("t1", "direct"), ("t1", "on")])),
    ("REQ-029", "accepted rate wrong", _set(["report", "classes", "short", "on", "accepted_rate"], 0.5)),
    ("REQ-029", "cost not per accepted", _set(["report", "classes", "short", "on", "cost_per_accepted"], 0.02)),
    ("REQ-029", "tokens wrong", _set(["report", "classes", "short", "direct", "fresh_input_tokens"], 999)),
    ("REQ-029", "p50 wrong", _set(["report", "classes", "short", "on", "p50_seconds"], 1.3)),
    ("REQ-029", "class missing", _set(["report"], {"classes": {}})),
    ("REQ-030", "good run refused", _set(["pass"], False)),
    ("REQ-030", "token drop too small", _set(["fail_tokens"], True)),
    ("REQ-030", "lower accepted rate", _set(["fail_accept"], None)),
    ("REQ-030", "short tasks costlier", _set(["fail_short_cost"], True)),
    ("REQ-031", "not available", _set(["available"], False)),
    ("REQ-031", "available without dependency", _set(["available_missing"], True)),
    ("REQ-031", "ceiling not raised", _set(["raised"], 100)),
    ("REQ-031", "limit leaked", _set(["other"], 150)),
    ("REQ-031", "seconds ignored", _set(["fast"], {"out": out(None), "elapsed": 30.0})),
    ("REQ-035", "toolset not inherited", _set(["child_toolsets"], ["file"])),
    ("REQ-035", "no codemode definition", _set(["child_defs"], ["read_file"])),
    ("REQ-035", "child run fails", _set(["child_out"], err("codemode is not registered"))),
]


def _check(req: str):
    name = "check_req_%s" % req[4:]
    return getattr(modes, name, None) or getattr(ops, name)


@pytest.mark.parametrize("req", sorted(GOOD))
def test_check_conforming_observation_accepted(req):
    assert _check(req)(GOOD[req]()) == []


@pytest.mark.parametrize(("req", "label", "change"), BAD, ids=["%s-%s" % (r, lbl) for r, lbl, _ in BAD])
def test_check_violating_observation_rejected(req, label, change):
    run_cases(_check(req), req, GOOD[req], change)


def test_every_modes_and_ops_check_has_both_halves():
    checks = {"REQ-%s" % n[10:] for mod in (modes, ops) for n in dir(mod) if n.startswith("check_req_")}
    assert checks == set(GOOD) == {r for r, _, _ in BAD}
