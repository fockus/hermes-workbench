"""Pure judgments for the step lifecycle, live control, tools, model/effort/schema and network.

Each `check_*` takes observations (argv lists, recorded fake-harness invocations, result
dicts, timings) and returns the list of breaches as `CONTRACT VIOLATION REQ-NNN: ...` lines.
No product import and no I/O here, so the unit tests feed them conforming and violating
observations directly.
"""

from __future__ import annotations

import dataclasses
import inspect
import json

from hr_contract_support import violation

STEP_FIELDS = ("task_id", "role", "harness", "model", "effort", "prompt", "agent_type", "output_schema",
               "step_file", "cwd", "mb_path", "read_only", "network", "idle_timeout", "hard_timeout",
               "session_id", "lane", "risk")
RESULT_FIELDS = ("reply", "step_file", "session_id", "harness", "model", "effort", "auth_method", "structured",
                 "schema_errors", "tokens", "fallback_used", "exit_status")
RUNNER_METHODS = {"run_step": ("step",), "send": ("task_id", "text", "mode"), "stop": ("task_id",),
                  "resume": ("task_id",)}


def opt(argv: list[str], *names: str):
    for i, arg in enumerate(argv):
        for name in names:
            if arg == name and i + 1 < len(argv):
                return argv[i + 1]
            if arg.startswith(name + "="):
                return arg.split("=", 1)[1]
    return None


def config_values(argv: list[str]) -> dict:
    """Codex `-c key=value` overrides as a dict."""
    out = {}
    for i, arg in enumerate(argv[:-1]):
        if arg in ("-c", "--config") and "=" in argv[i + 1]:
            key, value = argv[i + 1].split("=", 1)
            out[key.strip()] = value.strip().strip('"')
    return out


def _fields(cls) -> tuple[str, ...]:
    return tuple(f.name for f in dataclasses.fields(cls)) if dataclasses.is_dataclass(cls) else ()


def check_step_contract(api) -> list[str]:
    out = []
    for name, wanted in (("StepSpec", STEP_FIELDS), ("StepResult", RESULT_FIELDS)):
        cls = getattr(api, name, None)
        if cls is None or not dataclasses.is_dataclass(cls):
            out.append(violation("REQ-001", "%s is not a dataclass exported by harnessrunner.api" % name))
            continue
        if not cls.__dataclass_params__.frozen:
            out.append(violation("REQ-001", "%s is not frozen" % name))
        missing = [f for f in wanted if f not in _fields(cls)]
        if missing:
            out.append(violation("REQ-001", "%s lacks fields %s" % (name, missing)))
    for name in ("HarnessRunner", "Runner"):
        cls = getattr(api, name, None)
        if cls is None:
            out.append(violation("REQ-001", "harnessrunner.api does not export %s" % name))
            continue
        for method, params in RUNNER_METHODS.items():
            fn = getattr(cls, method, None)
            if fn is None:
                out.append(violation("REQ-001", "%s has no %s()" % (name, method)))
                continue
            got = [p for p in inspect.signature(fn).parameters if p != "self"]
            if tuple(got[: len(params)]) != params:
                out.append(violation("REQ-001", "%s.%s%s differs from the contract %s" % (name, method, tuple(got),
                                                                                         params)))
    return out


def check_result_shape(results: list, result_cls) -> list[str]:
    out = []
    for result in results:
        if result_cls is None or not isinstance(result, result_cls):
            out.append(violation("REQ-001", "run_step returned %r, not a StepResult" % type(result).__name__))
        elif not getattr(result, "session_id", None):
            out.append(violation("REQ-001", "StepResult of harness %s has no session_id" % result.harness))
    return out


def check_headless_json(harness: str, argv: list[str]) -> list[str]:
    if harness == "claude-code":
        ok = ("-p" in argv or "--print" in argv) and opt(argv, "--output-format") == "stream-json"
    else:
        ok = argv[:1] == ["exec"] and "--json" in argv
    return [] if ok else [violation("REQ-002", "%s was not started headless with JSON output: %s" % (harness, argv))]


def resumed_with(harness: str, argv: list[str], session: str) -> bool:
    if harness == "claude-code":
        return opt(argv, "--resume", "-r") == session
    if harness == "codex":
        return argv[:2] == ["exec", "resume"] and session in argv
    return opt(argv, "--session-id", "--session") == session


def check_fix_round(harness: str, first: str, argv: list[str], second: str) -> list[str]:
    out = []
    if not resumed_with(harness, argv, first):
        out.append(violation("REQ-002", "%s fix round did not resume session %s: %s" % (harness, first, argv)))
    if second != first:
        out.append(violation("REQ-002", "%s fix round changed the session id %s -> %s" % (harness, first, second)))
    return out


def check_restart_resume(harness: str, session: str, argv: list[str] | None, result_session) -> list[str]:
    if argv is None or not resumed_with(harness, argv, session) or result_session != session:
        return [violation("REQ-029", "after a restart %s was not resumed from session %s (argv %s, result %s)"
                          % (harness, session, argv, result_session))]
    return []


def check_stop(elapsed: float, alive: list[int]) -> list[str]:
    out = []
    if elapsed > 10:
        out.append(violation("REQ-030", "stop took %.1f s (limit 10 s)" % elapsed))
    if alive:
        out.append(violation("REQ-030", "processes still alive after stop: %s" % alive))
    return out


def check_live_steer(sent_at: float, stdin: list[dict], text: str) -> list[str]:
    hits = [r["t"] for r in stdin if text in r.get("stdin", "")]
    if not hits:
        return [violation("REQ-003", "the steer %r never reached the live harness's stdin" % text)]
    if hits[0] - sent_at > 5:
        return [violation("REQ-003", "the steer reached stdin after %.1f s (limit 5 s)" % (hits[0] - sent_at))]
    return []


def check_codex_queue(calls: list[dict], session: str, text: str) -> list[str]:
    later = [c["argv"] for c in calls[1:]]
    if not any(resumed_with("codex", a, session) and any(text in x for x in a) for a in later):
        return [violation("REQ-003", "the queued Codex message was not delivered through exec resume %s: %s"
                          % (session, later))]
    return []


def check_idle(calls: list[dict], session: str, exit_status) -> list[str]:
    out = []
    if len(calls) != 2:
        out.append(violation("REQ-019", "a silent step ran %d times (want: start + one resume)" % len(calls)))
    elif not resumed_with("claude-code", calls[1]["argv"], session):
        out.append(violation("REQ-019", "the second run did not resume session %s" % session))
    if not exit_status:
        out.append(violation("REQ-019", "a step silent twice did not fail (exit_status %r)" % exit_status))
    return out


def check_tools(names) -> list[str]:
    missing = [n for n in ("harness_list", "harness_read", "harness_send", "harness_stop", "harness_resume")
               if n not in names]
    return [violation("REQ-020", "tools not registered: %s" % missing)] if missing else []


def check_list_output(text: str, expected: dict) -> list[str]:
    lines = text.lower()
    return [violation("REQ-020", "harness_list does not show %s as %s" % (task, state))
            for task, state in expected.items() if task.lower() not in lines or state not in lines]


def check_read_bounded(text: str, stream_bytes: int, tail_marker: str) -> list[str]:
    out = []
    if len(text) > 65536 or len(text) >= stream_bytes:
        out.append(violation("REQ-020", "harness_read returned %d chars of a %d-byte stream" % (len(text),
                                                                                           stream_bytes)))
    if tail_marker not in text:
        out.append(violation("REQ-020", "harness_read does not include the stream tail"))
    return out


def check_model_effort(harness: str, argv: list[str], model: str, effort: str) -> list[str]:
    if harness == "claude-code":
        got = (opt(argv, "--model"), opt(argv, "--effort"))
    else:
        got = (opt(argv, "-m", "--model"), config_values(argv).get("model_reasoning_effort"))
    if got != (model, effort):
        return [violation("REQ-004", "%s got model/effort %s, want %s" % (harness, got, (model, effort)))]
    return []


def check_effort_fallback(argv_effort, want_value: str, result_effort, diagnostics: str) -> list[str]:
    out = []
    if argv_effort != want_value or result_effort != "max":
        out.append(violation("REQ-005", "xhigh on a harness without it ran as %r and was recorded as %r "
                             "(want %r recorded as 'max')" % (argv_effort, result_effort, want_value)))
    if "xhigh" not in diagnostics.lower():
        out.append(violation("REQ-005", "no warning mentions the missing xhigh level"))
    return out


def check_schema_passed(harness: str, call: dict, schema: dict) -> list[str]:
    raw = opt(call["argv"], "--json-schema") if harness == "claude-code" else call.get("--output-schema")
    try:
        passed = json.loads(raw) if raw else None
    except ValueError:
        passed = None
    if passed != schema:
        return [violation("REQ-006", "%s did not receive the step schema natively (got %r)" % (harness, raw))]
    return []


def check_schema_result(result: dict, valid: bool, calls: int) -> list[str]:
    out = []
    if valid and (not isinstance(result.get("structured"), dict) or result.get("schema_errors")):
        out.append(violation("REQ-006", "a valid answer did not come back as structured output: %r" % result))
    if not valid and (result.get("structured") is not None or not result.get("schema_errors")):
        out.append(violation("REQ-006", "an answer missing a required field gave no schema errors: %r" % result))
    if calls != 1:
        out.append(violation("REQ-006", "the schema step ran %d times (no retry allowed)" % calls))
    return out


def check_network(argv: list[str], network: bool) -> list[str]:
    on = config_values(argv).get("sandbox_workspace_write.network_access") == "true"
    if on != network:
        return [violation("REQ-014", "network=%s step ran Codex with network %s: %s" % (network, on, argv))]
    return []
