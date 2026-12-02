"""Fixture helpers for the unit tests of the code-mode contract checks."""

from __future__ import annotations

import copy
import json
from typing import Any, Callable

from cm_contract_support import parse_output

NOTHING = object()


def out(result: Any = NOTHING, error: str | None = None, logs: str = "", metrics: str = "calls=1 duration=12ms",
        spill: list | None = None, extra: str = "") -> dict:
    """A codemode tool output as parse_output returns it."""
    body = {"result_json": None if result is NOTHING else json.dumps(result), "logs": logs, "metrics": metrics,
            "error": error, "spill_paths": spill or []}
    raw = json.dumps(body)
    parsed = parse_output(raw)
    if extra:
        parsed["raw"] = raw + extra
    return parsed


def err(message: str) -> dict:
    return out(error=message)


def mutated(good: Callable[[], dict], change: Callable[[dict], Any]) -> dict:
    obs = copy.deepcopy(good())
    change(obs)
    return obs


def run_cases(check: Callable[[dict], list], req: str, good: Callable[[], dict], change: Callable[[dict], Any]) -> list:
    lines = check(mutated(good, change))
    assert lines, "the check accepted a violating observation"
    assert all(line.startswith("%s violated: " % req) for line in lines), lines
    return lines
