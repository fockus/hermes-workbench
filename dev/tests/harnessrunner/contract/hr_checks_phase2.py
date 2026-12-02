"""Pure judgments for the phase-2 harness pieces: the Pi adapter (REQ-002/003/004/006/010) and
the uc bridge (REQ-021). Same shape as hr_checks_run."""

from __future__ import annotations

import shutil

from hr_checks_run import opt
from hr_contract_support import violation


def check_pi_start(argv: list[str], model: str, thinking: str) -> list[str]:
    out = []
    if opt(argv, "--mode") not in ("rpc", "json"):
        out.append(violation("REQ-002", "Pi was not started headless with JSON output: %s" % argv))
    if opt(argv, "--model") != model or opt(argv, "--thinking") != thinking:
        out.append(violation("REQ-004", "Pi got model/thinking %s, want %s" % (
            (opt(argv, "--model"), opt(argv, "--thinking")), (model, thinking))))
    return out


def check_pi_schema_prompt(stdin: list[dict], prop: str, result: dict) -> list[str]:
    out = []
    if not any(prop in r.get("stdin", "") for r in stdin):
        out.append(violation("REQ-006", "the output schema did not reach the Pi prompt"))
    if result.get("structured") is not None or not result.get("schema_errors"):
        out.append(violation("REQ-006", "a Pi answer missing a required field gave no schema errors: %r" % result))
    return out


def check_paid_api(allowed: dict, refused: dict, refused_calls: int) -> list[str]:
    out = []
    if allowed.get("exit_status") or allowed.get("auth_method") != "api":
        out.append(violation("REQ-010", "an allowlisted Pi provider did not run as api: %r" % allowed))
    if refused_calls or not refused.get("exit_status"):
        out.append(violation("REQ-010", "a Pi provider outside the allowlist was started: %r" % refused))
    return out


def check_uc_bridge(env_path: str, mcp_config, comments: list[str], texts: tuple, failed) -> list[str]:
    out = []
    if not shutil.which("uc", path=env_path or ""):
        out.append(violation("REQ-021", "no `uc` command on the harness PATH"))
    if not mcp_config:
        out.append(violation("REQ-021", "the harness got no MCP bridge config"))
    missing = [t for t in texts if not any(t in c for c in comments)]
    if missing:
        out.append(violation("REQ-021", "uc messages did not reach the shared queue: %s" % missing))
    if not failed:
        out.append(violation("REQ-021", "`uc fail` did not fail the step"))
    return out
