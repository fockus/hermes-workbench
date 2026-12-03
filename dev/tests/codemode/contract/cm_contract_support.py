"""Shared pieces of the code-mode contract checkers (spec Task 1).

* A breach of a requirement is the line ``REQ-NNN violated: <reason>`` printed at column 0 through
  ``pytest.fail(..., pytrace=False)``: the signature the contract gate matches (``^REQ-NNN violated: ``).
* The product being absent (``import codemode`` raising an ImportError named ``codemode[.*]``) is a
  breach of the requirement under check. Every other error propagates unchanged, so a broken checker
  stays a foreign failure.
* A missing prerequisite fails with ``PREREQUISITE MISSING: ...``, never with the breach marker.

This module holds only pure helpers (no Hermes import at module level): the pure checks and their
unit tests use it without the Hermes runtime.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

import pytest

SHAPE_KEYS = ("result_json", "logs", "metrics", "error", "spill_paths")
CHARS_PER_TOKEN = 4
MISSING = object()


def violation(req: str, reason: str) -> str:
    return "%s violated: %s" % (req, reason)


def report(violations: list[str]) -> None:
    """Fail with every breach on its own column-0 line; pass when there is none."""
    if violations:
        pytest.fail("\n".join(violations), pytrace=False)


def breach(req: str, reason: str) -> None:
    report([violation(req, reason)])


def prerequisite(reason: str) -> None:
    pytest.fail("PREREQUISITE MISSING: %s" % reason, pytrace=False)


def parse_output(raw: Any) -> dict:
    """The codemode tool output as a dict of the ScriptResult fields plus ``raw`` and ``shape_ok``."""
    text = raw if isinstance(raw, str) else json.dumps(raw, default=str)
    out = {"raw": text, "result_json": None, "logs": "", "metrics": "", "error": None,
           "spill_paths": [], "shape_ok": False}
    try:
        obj = json.loads(text)
    except (TypeError, ValueError):
        return out
    if not isinstance(obj, dict):
        return out
    out.update({k: obj.get(k) for k in ("result_json", "error")})
    out["logs"] = obj.get("logs") or ""
    out["metrics"] = obj.get("metrics") or ""
    out["spill_paths"] = [str(p) for p in obj.get("spill_paths") or []]
    out["shape_ok"] = all(k in obj for k in SHAPE_KEYS)
    return out


def value(out: dict) -> Any:
    """The script's last expression, parsed; MISSING when there is none."""
    raw = out.get("result_json")
    if not isinstance(raw, str):
        return MISSING
    try:
        return json.loads(raw)
    except ValueError:
        return MISSING


def failed(out: dict) -> bool:
    return bool(out.get("error"))


def text(out: dict) -> str:
    return out.get("raw") or ""


def est_tokens(s: str | None) -> int:
    return math.ceil(len(s or "") / CHARS_PER_TOKEN)


def names_line(s: str, n: int) -> bool:
    """Does the text point at line ``n`` (``line 3``, ``line: 3``, ``main.py:3:1``)?"""
    return re.search(r"(?i)\bline\W{0,3}%d\b|[\w.>)\]]:%d(?::\d+)?\b" % (n, n), s or "") is not None


def one_line(s: str | None) -> bool:
    return bool((s or "").strip()) and "\n" not in (s or "").strip()


def qualified(items: Any) -> list[str]:
    """``search_tools`` / ``ALL_TOOLS`` entries as qualified names (strings or dicts with ``name``)."""
    if not isinstance(items, list):
        return []
    out = []
    for item in items:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict) and isinstance(item.get("name"), str):
            out.append(item["name"])
    return out


def stub_return(stub: str | None, name: str) -> str | None:
    """The return annotation of ``async def <name>(...) -> X:`` in a describe_tool stub."""
    m = re.search(r"async\s+def\s+%s\s*\((?:.|\n)*?\)\s*->\s*([^\n]+?)\s*:\s*(?:$|\n|\.\.\.|\"\"\")"
                  % re.escape(name), stub or "")
    return m.group(1).strip() if m else None
