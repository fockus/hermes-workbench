"""CM-BULK: a script error that names a failed tool, a bad call or a refused import carries the help to fix it."""

from types import SimpleNamespace

import pytest

from codemode import hints, sdk

READ = {"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}, "offset": {"type": "integer"}}}


def _sdk(description="Read a text file."):
    entry = SimpleNamespace(name="read_file", toolset="cm-fake", schema={"description": description, "parameters": READ})
    return sdk.build_sdk([entry], {}, {})


def test_a_failed_tool_error_gets_that_tools_stub_appended():
    built = _sdk()
    error = "Traceback ...\nRuntimeError: tools.read_file failed: File not found"

    out = hints.explain(error, built)

    assert out.startswith(error)
    assert built.resolve("tools.read_file").stub.strip() in out
    assert len(out) - len(error) <= 600


def test_a_wrong_argument_type_error_gets_the_stub_appended():
    out = hints.explain("TypeError: tools.read_file takes at most 2 positional arguments", _sdk())

    assert "async def read_file(path: str, offset: int = ...)" in out


def test_a_long_stub_is_cut_to_600_characters_and_keeps_the_signature():
    out = hints.explain("RuntimeError: tools.read_file failed: x", _sdk("Long text. " * 200))

    assert len(out) - len("RuntimeError: tools.read_file failed: x") <= 600
    assert "async def read_file(path: str" in out


@pytest.mark.parametrize("name", ["ModuleNotFoundError", "ImportError", "main.py:1:8: error[unresolved-import]"])
def test_a_refused_import_gets_the_importable_list(name):
    out = hints.explain("%s: No module named 'subprocess'" % name, _sdk())

    assert "json" in out and "pathlib" in out and "subprocess" not in out.split("\n", 1)[1]
    assert len(out) <= len(name) + len(": No module named 'subprocess'") + 600


@pytest.mark.parametrize("error", [
    None, "", "ValueError: nothing about tools here", "KeyError: 'ImportError'",
    "ValueError: bad value 'ModuleNotFoundError' and unresolved-import in a name", "RuntimeError: tools.no_such failed: boom",
])
def test_other_errors_are_left_unchanged(error):
    assert hints.explain(error, _sdk()) == error


@pytest.fixture
def runtime(monty, hermes, isolated_home, monkeypatch):
    from codemode import runtime as rt

    monkeypatch.setattr(sdk, "RESULT_SCHEMAS", {})
    handler = rt.Runtime(monty.binary)
    yield handler
    handler.close()


def test_the_handler_types_the_real_read_file_and_explains_a_refused_import(runtime):
    import json

    stub = json.loads(runtime.handle({"code": 'describe_tool("tools.read_file")'}))["result_json"]
    refused = json.loads(runtime.handle({"code": "import subprocess"}))

    assert "ReadFileResult" in stub and "<n>|" in stub
    assert "unresolved-import" in refused["error"] and "Importable modules: os, sys, json" in refused["error"]
