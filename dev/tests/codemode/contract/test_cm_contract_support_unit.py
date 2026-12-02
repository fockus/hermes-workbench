"""Unit tests of the shared contract-checker support: output parsing, the breach marker and the red
reason for an absent product, plus registry coverage of every gated requirement."""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

import pytest
from cm_contract_bench import import_product
from cm_contract_support import (MISSING, names_line, parse_output, prerequisite, qualified, report, stub_return,
                                 value, violation)

HERE = Path(__file__).parent
TASKS = HERE.parents[2] / ".memory-bank" / "specs" / "code-mode" / "tasks.md"


def test_parse_output_script_result_fields_read():
    raw = json.dumps({"result_json": "[1, 2]", "logs": "hi", "metrics": "calls=0", "error": None, "spill_paths": ["/p"]})
    out = parse_output(raw)
    assert out["shape_ok"] and value(out) == [1, 2] and out["spill_paths"] == ["/p"] and out["raw"] == raw


def test_parse_output_plain_text_has_no_shape_or_value():
    out = parse_output("Traceback: boom")
    assert not out["shape_ok"] and value(out) is MISSING and out["raw"] == "Traceback: boom"


@pytest.mark.parametrize("text", ["line 3", "Line: 3", "main.py:3:1", "<script>:3", "(line 3)"])
def test_names_line_common_diagnostic_forms_match(text):
    assert names_line(text, 3)


@pytest.mark.parametrize("text", ["line 13", "main.py:30:1", "3 errors"])
def test_names_line_other_numbers_do_not_match(text):
    assert not names_line(text, 3)


def test_stub_return_reads_annotation_and_misses_other_names():
    stub = "async def f(a: int) -> Rows:\n    ...\n\nasync def g() -> Any: ..."
    assert stub_return(stub, "f") == "Rows" and stub_return(stub, "g") == "Any" and stub_return(stub, "h") is None


def test_qualified_accepts_strings_and_named_dicts_only():
    assert qualified(["tools.a", {"name": "mcp.s.b"}, {"x": 1}, 3]) == ["tools.a", "mcp.s.b"]
    assert qualified(None) == []


def test_report_breach_lines_fail_at_column_zero_without_trace():
    with pytest.raises(pytest.fail.Exception) as info:
        report([violation("REQ-007", "a"), violation("REQ-007", "b")])
    assert info.value.pytrace is False
    assert [ln for ln in info.value.msg.splitlines() if re.match(r"^REQ-007 violated: ", ln)] == \
        ["REQ-007 violated: a", "REQ-007 violated: b"]


def test_report_no_breach_passes():
    report([])


def test_prerequisite_failure_never_carries_the_breach_marker():
    with pytest.raises(pytest.fail.Exception) as info:
        prerequisite("codemode/.deps/cp314 is missing")
    assert not re.search(r"(?m)^REQ-[0-9]+ violated: ", info.value.msg)


def test_import_product_absent_plugin_reports_declared_red(monkeypatch):
    monkeypatch.setitem(sys.modules, "codemode", None)
    with pytest.raises(pytest.fail.Exception) as info:
        import_product("REQ-001", fresh=False)
    assert re.match(r"^REQ-001 violated: codemode is not importable", info.value.msg)


def test_import_product_foreign_import_error_propagates(monkeypatch):
    with pytest.raises(ImportError):
        import_product("REQ-001", "cm_no_such_helper_module", fresh=False)


def _registry() -> list[dict]:
    block = re.search(r"```json Contract-checkers\n(.*?)^```", TASKS.read_text(), re.M | re.S)
    return json.loads(block.group(1))["checkers"]


@pytest.mark.skipif(not TASKS.is_file(), reason="the specs live in the private Memory Bank")
def test_every_registry_checker_names_one_test_in_its_file():
    for checker in _registry():
        tree = ast.parse((HERE.parents[2] / checker["path"]).read_text())
        tests = [n.name for n in tree.body if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")]
        assert "test_" + checker["id"] in tests, checker["id"]
        assert checker["argv"][-1] == "test_" + checker["id"]
