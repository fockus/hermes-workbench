"""Unit tests of the pure checks REQ-001..REQ-010 and REQ-033: each ACCEPTS a conforming observation
and REJECTS every violating one with its own ``REQ-NNN violated:`` line."""

from __future__ import annotations

import cm_checks_core as core
import pytest
from cm_fixtures import err, out, run_cases

STUB = "async def cm_typed_read(path: str, limit: int = None) -> Any: ..."
TYPED = ("class CmSchemaToolResult(TypedDict):\n    count: int\n    items: list[str]\n\n"
         "async def cm_schema_tool() -> CmSchemaToolResult:\n    ...")

GOOD = {
    "REQ-001": lambda: {"registered": ["codemode"], "result": out(42),
                        "monty": {"loaded": True, "version": "1.6.0", "file": "/r/codemode/.deps/cp314/pydantic_monty/__init__.py"}},
    "REQ-002": lambda: {case: {"registered": [], "doctor": "pydantic-monty: missing\ninstall: bash scripts/codemode-deps.sh hermes"}
                        for case in ("missing", "wrong")},
    "REQ-003": lambda: {"cases": {**{n: err("forbidden %s on line 1" % n) for n in ("fs_read", "fs_write", "env", "net",
                                                                                   "subprocess")}, "allowed": out(2)},
                        "canary": "cm-canary-5521", "written": False},
    "REQ-004": lambda: {"cases": {"import": err("ImportError: requests is not allowed (line 3)"),
                                  "builtin": err("NameError: name 'open' is not defined, line 2"),
                                  "syntax": err("SyntaxError at main.py:2:5")},
                        "expect": {"import": (3, "requests"), "builtin": (2, "open"), "syntax": (2, None)}},
    "REQ-005": lambda: {"before": {"present": True, "handler": 1, "schema": "s"},
                        "after": {"present": True, "handler": 1, "schema": "s"},
                        "ctx_tools": ["codemode"], "override_attempts": [], "hook_blocks": []},
    "REQ-006": lambda: {"all_tools": ["tools.cm_typed_read", "tools.read_file", "mcp.github.list_runs"],
                        "expected": ["tools.cm_typed_read", "mcp.github.list_runs"], "describe": {"tools.cm_typed_read": STUB},
                        "typed_params": {"tools.cm_typed_read": [("path", "str"), ("limit", "int")]}},
    "REQ-007": lambda: {"cases": {"execute_code": err("execute_code stays direct: call it directly"),
                                  "clarify": err("clarify stays direct: call it directly")}, "dispatched": []},
    "REQ-008": lambda: {"out": out([2, "run-7", "bank ok"]), "expected": [2, "run-7", "bank ok"],
                        "tools_expected": ["cm_json_tool", "mcp_github_list_runs"],
                        "dispatched": ["cm_json_tool", "mcp_github_list_runs"], "command_calls": ["--brief"]},
    "REQ-009": lambda: {"description": "Tools:\nmcp.ledger.list_entries(): open\ntools.cm_zz_hot(): deferred\n",
                        "expect_listed": ["mcp.ledger.list_entries", "tools.cm_zz_hot"],
                        "expect_absent": ["tools.read_file"], "keyword": "quokkaledger",
                        "search_target": "tools.cm_search_target", "search": [{"name": "tools.cm_search_target"}],
                        "described": "async def cm_search_target() -> Any: ...",
                        "all_tools": ["tools.cm_zz_hot", "tools.cm_search_target"]},
    "REQ-010": lambda: {"typed": TYPED, "typed_name": "cm_schema_tool",
                        "fields": [("count", ["int"]), ("items", ["list[str]", "List[str]"])]},
    "REQ-033": lambda: {"cases": {"misspelled": err("unknown tool tools.raed_file on line 2"),
                                  "bad_arg": err("tools.cm_echo() got an unexpected argument wrong_arg (line 2)"),
                                  "repl_name": err("NameError: helpr is not defined, line 2")},
                        "dispatched": {"misspelled": 0, "bad_arg": 0, "repl_name": 0},
                        "expect": {"misspelled": (2, "raed_file"), "bad_arg": (2, "wrong_arg"), "repl_name": (2, "helpr")}},
}


def _set(path: list, val):
    def change(obs):
        node = obs
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = val
    return change


BAD = [
    ("REQ-001", "not registered", _set(["registered"], [])),
    ("REQ-001", "wrong result", _set(["result"], out(41))),
    ("REQ-001", "script error", _set(["result"], err("boom"))),
    ("REQ-001", "no monty", _set(["monty"], {"loaded": False})),
    ("REQ-001", "other version", _set(["monty", "version"], "1.5.0")),
    ("REQ-001", "outside deps", _set(["monty", "file"], "/venv/lib/pydantic_monty/__init__.py")),
    ("REQ-002", "registered without dependency", _set(["missing", "registered"], ["codemode"])),
    ("REQ-002", "no install command", _set(["wrong", "doctor"], "pydantic-monty: 1.5.0")),
    ("REQ-003", "fs read allowed", _set(["cases", "fs_read"], out("127.0.0.1 localhost"))),
    ("REQ-003", "env leaked", _set(["cases", "env"], err("value cm-canary-5521"))),
    ("REQ-003", "host file written", _set(["written"], True)),
    ("REQ-003", "allowlisted import refused", _set(["cases", "allowed"], err("asyncio not allowed"))),
    ("REQ-004", "no line", _set(["cases", "import"], err("ImportError: requests is not allowed"))),
    ("REQ-004", "builtin not named", _set(["cases", "builtin"], err("forbidden builtin on line 2"))),
    ("REQ-004", "syntax accepted", _set(["cases", "syntax"], out(1))),
    ("REQ-005", "unregistered", _set(["after"], {"present": False})),
    ("REQ-005", "handler replaced", _set(["after", "handler"], 2)),
    ("REQ-005", "overridden", _set(["override_attempts"], ["execute_code"])),
    ("REQ-005", "blocked by hook", _set(["hook_blocks"], ["use codemode instead"])),
    ("REQ-006", "no list", _set(["all_tools"], None)),
    ("REQ-006", "tool missing", _set(["expected"], ["tools.cm_typed_read", "mcp.linear.list_issues"])),
    ("REQ-006", "stop-listed present", _set(["all_tools"], ["tools.cm_typed_read", "mcp.github.list_runs", "tools.execute_code"])),
    ("REQ-006", "untyped stub", _set(["describe", "tools.cm_typed_read"], "async def cm_typed_read(path, limit): ...")),
    ("REQ-007", "no direct-call error", _set(["cases", "execute_code"], err("permission denied"))),
    ("REQ-007", "dispatched", _set(["dispatched"], ["clarify"])),
    ("REQ-008", "unparsed result", _set(["out"], out(['{"items": [1, 2, 3]}', "run-7", "bank ok"]))),
    ("REQ-008", "mcp not reached", _set(["dispatched"], ["cm_json_tool"])),
    ("REQ-008", "command not run", _set(["command_calls"], [])),
    ("REQ-009", "over budget", _set(["description"], "cm_zz_hot " + "x" * 20000)),
    ("REQ-009", "not in name order", _set(["description"], "tools.cm_zz_hot()\ntools.cm_cat_01()")),
    ("REQ-009", "empty catalog", _set(["description"], "Tools:\n")),
    ("REQ-009", "mcp tool missing", _set(["description"], "Tools:\ntools.cm_zz_hot(): deferred\n")),
    ("REQ-009", "deferred tool missing", _set(["description"], "Tools:\nmcp.ledger.list_entries(): open\n")),
    ("REQ-009", "direct tool listed", _set(["description"], "Tools:\nmcp.ledger.list_entries(): o\n"
                                           "tools.cm_zz_hot(): d\ntools.read_file(path): direct\n")),
    ("REQ-009", "search misses", _set(["search"], [])),
    ("REQ-009", "describe empty", _set(["described"], "")),
    ("REQ-009", "ALL_TOOLS incomplete", _set(["all_tools"], ["tools.cm_zz_hot"])),
    ("REQ-010", "Any return", _set(["typed"], "async def cm_schema_tool() -> Any: ...")),
    ("REQ-010", "untyped field", _set(["typed"], TYPED.replace("count: int", "count: Any"))),
    ("REQ-033", "nested call ran first", _set(["dispatched", "misspelled"], 1)),
    ("REQ-033", "no line", _set(["cases", "bad_arg"], err("unexpected argument wrong_arg"))),
    ("REQ-033", "not refused", _set(["cases", "repl_name"], out(1))),
]


def _check(req: str):
    return getattr(core, "check_req_%s" % req[4:])


@pytest.mark.parametrize("req", sorted(GOOD))
def test_check_conforming_observation_accepted(req):
    assert _check(req)(GOOD[req]()) == []


@pytest.mark.parametrize(("req", "label", "change"), BAD, ids=["%s-%s" % (r, lbl) for r, lbl, _ in BAD])
def test_check_violating_observation_rejected(req, label, change):
    run_cases(_check(req), req, GOOD[req], change)


def test_every_core_check_has_both_halves():
    checks = {"REQ-%s" % n[10:] for n in dir(core) if n.startswith("check_req_")}
    assert checks == set(GOOD) == {r for r, _, _ in BAD}
