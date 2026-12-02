"""CM-BULK: result schemas of read_file, search_files, terminal and patch make their stubs typed (REQ-010)."""

import pytest

from codemode import results, sdk, stubs

_BOOL = {"type": "boolean"}

# realistic payloads, as Hermes's file_operations_common.py / terminal_tool.py build them
PAYLOADS = {
    "read_file": [
        {"content": "     1|import os\n     2|", "total_lines": 2, "file_size": 11, "truncated": False,
         "hint": "Use offset=3 to continue reading (showing 1-2 of 2 lines)"},
        {"error": "File not found: /x/a.py", "not_found": True, "similar_files": ["/x/b.py"]},
    ],
    "search_files": [
        {"total_count": 1, "matches": [{"path": "a.py", "line": 3, "content": "x = 1"}], "truncated": False},
        {"total_count": 2, "matches_text": "a.py:3:x", "matches_format": "grep", "files": ["a.py"],
         "counts": {"a.py": 2}, "warning": "capped", "error": "bad regex"},
    ],
    "terminal": [{"output": "a.txt", "exit_code": 0, "error": None},
                 {"output": "", "exit_code": -1, "status": "blocked", "error": "BLOCKED"},
                 {"output": "started", "session_id": "proc_7", "pid": 7, "exit_code": 0, "notify_on_complete": True,
                  "promoted_from_foreground": "started as a tracked background process"}],
    "patch": [{"success": True, "diff": "--- a", "files_modified": ["a.py"], "files_created": [],
               "files_deleted": []},
              {"success": True, "no_change": True, "note": "same text", "error": "none"}],
}


@pytest.fixture(autouse=True)
def isolated_schemas(monkeypatch):
    monkeypatch.setattr(sdk, "RESULT_SCHEMAS", {})


def _entry(name):
    from types import SimpleNamespace

    return SimpleNamespace(name=name, toolset="cm-fake", schema={"description": name, "parameters": {}})


@pytest.mark.parametrize("tool", sorted(PAYLOADS))
def test_register_builtin_types_each_tool_stub_and_covers_a_realistic_payload(tool):
    results.register_builtin()
    built = sdk.build_sdk([_entry(tool)], {}).resolve("tools." + tool)

    assert "-> %sResult" % stubs.pascal(tool) in built.stub and "TypedDict" in built.stub
    for payload in PAYLOADS[tool]:
        assert set(payload) <= set(results.BUILTIN[tool]["properties"])


def test_the_read_file_stub_says_each_line_carries_its_number():
    results.register_builtin()

    stub = sdk.build_sdk([_entry("read_file")], {}).resolve("tools.read_file").stub

    assert "content: str  # each line is prefixed '<n>|'" in stub


def test_register_builtin_twice_leaves_the_same_schemas():
    results.register_builtin()
    first = dict(sdk.RESULT_SCHEMAS)
    results.register_builtin()

    assert sdk.RESULT_SCHEMAS == first and set(first) == {"read_file", "search_files", "terminal", "patch"}


def test_a_property_description_longer_than_80_characters_is_cut_in_the_stub_comment():
    schema = {"type": "object", "properties": {"a": {"type": "string", "description": "x " * 100}}}

    _, text = stubs.result_type("R", schema)

    comment = text.split("# ", 1)[1].splitlines()[0]
    assert len(comment) <= 80


def test_the_terminal_stub_lets_exit_code_be_none_for_a_command_yielded_to_the_background():
    results.register_builtin()

    stub = sdk.build_sdk([_entry("terminal")], {}).resolve("tools.terminal").stub

    assert "exit_code: int | None" in stub


def test_a_yielded_command_reaches_a_script_with_the_exit_code_its_schema_declares(monty, hermes):
    from cm_script_tools import RAN, Tools, fake_executor

    results.register_builtin()
    allowed = results.TERMINAL["properties"]["exit_code"]["type"]
    executor = fake_executor(monty)
    try:
        out = executor.run("cm-exit", 'r = await tools.terminal(command="slow")\n[r["exit_code"], r["status"]]',
                           Tools())
    finally:
        executor.close()

    assert out.error is None and out.value == [None, "yielded_to_background"]
    assert RAN["slow"]["exit_code"] is None and "null" in allowed


def test_register_builtin_keeps_a_schema_another_plugin_registered_for_the_same_tool():
    extended = {"type": "object", "properties": {"output": {"type": "string"}, "persist_on_release": _BOOL}}
    sdk.register_result_schema("terminal", extended)

    results.register_builtin()

    assert sdk.RESULT_SCHEMAS["terminal"] is extended and sdk.RESULT_SCHEMAS["patch"] is results.PATCH


def test_the_handler_keeps_a_plugin_extended_schema_across_calls(monty, hermes, isolated_home):
    import json

    from codemode import runtime as rt

    extended = {"type": "object", "properties": {"content": {"type": "string"}, "persist_on_release": _BOOL}}
    handler = rt.Runtime(monty.binary)
    try:
        handler.handle({"code": "1"})  # opens the pool: the built-in schemas go in
        sdk.register_result_schema("read_file", extended)
        stub = json.loads(handler.handle({"code": 'describe_tool("tools.read_file")'}))["result_json"]
    finally:
        handler.close()

    assert "persist_on_release: bool" in stub
