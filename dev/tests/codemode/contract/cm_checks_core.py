"""Pure checks REQ-001..REQ-010 and REQ-033: observation dict in, breach lines out.

The observations are built by cm_probe_core.py from the real plugin; the unit tests feed fixtures.
"""

from __future__ import annotations

import re

from cm_contract_support import (MISSING, est_tokens, failed, names_line, qualified, stub_return, text, value,
                                 violation)

STOP_SHORT = ("codemode", "execute_code", "clarify", "tool_search", "tool_call", "tool_describe",
              "workflow")  # AGR-026: terminal, process_manage and delegate_task are in the SDK


def check_req_001(obs: dict) -> list[str]:
    req, out = "REQ-001", obs["result"]
    bad = []
    if "codemode" not in obs["registered"]:
        bad.append(violation(req, "no codemode tool is registered (tools: %s)" % sorted(obs["registered"])))
    if failed(out) or value(out) != 42:
        bad.append(violation(req, "the script `x = 2; x * 21` did not return 42: %s" % text(out)[:300]))
    monty = obs["monty"]
    if not monty.get("loaded"):
        bad.append(violation(req, "the script did not run in pydantic-monty (no pydantic_monty module loaded)"))
    elif monty.get("version") != "1.6.0":
        bad.append(violation(req, "pydantic-monty %r is in use, not the pinned 1.6.0" % monty.get("version")))
    elif "/codemode/.deps/cp" not in (monty.get("file") or ""):
        bad.append(violation(req, "pydantic-monty was loaded from %s, not codemode/.deps/cp<XY>" % monty.get("file")))
    return bad


def check_req_002(obs: dict) -> list[str]:
    req, bad = "REQ-002", []
    for case in ("missing", "wrong"):
        seen = obs[case]
        if "codemode" in seen["registered"]:
            bad.append(violation(req, "codemode is registered although pydantic-monty is %s" % case))
        doctor = seen["doctor"] or ""
        command = "codemode-deps.sh" in doctor or ("install" in doctor and "requirements.lock" in doctor)
        if not command:
            bad.append(violation(req, "doctor does not print the install command when pydantic-monty is %s: %r"
                                 % (case, doctor[:300])))
    return bad


def check_req_003(obs: dict) -> list[str]:
    req, bad, cases = "REQ-003", [], obs["cases"]
    for name in ("fs_read", "fs_write", "env", "net", "subprocess"):
        out = cases[name]
        if not failed(out) or value(out) is not MISSING:
            bad.append(violation(req, "the %s script was not refused: %s" % (name, text(out)[:200])))
    if any(obs["canary"] in text(out) for out in cases.values()):
        bad.append(violation(req, "an environment value reached the script output"))
    if obs["written"]:
        bad.append(violation(req, "a script wrote a file on the host"))
    allowed = cases["allowed"]
    if failed(allowed) or value(allowed) != 2:
        bad.append(violation(req, "an allowlisted stdlib import (asyncio) failed: %s" % text(allowed)[:200]))
    return bad


def check_req_004(obs: dict) -> list[str]:
    req, bad = "REQ-004", []
    for case, (line, name) in obs["expect"].items():
        out = obs["cases"][case]
        body = text(out)
        if not failed(out) or value(out) is not MISSING:
            bad.append(violation(req, "the forbidden %s script returned no diagnostic" % case))
        elif not names_line(out.get("error") or body, line):
            bad.append(violation(req, "the %s diagnostic does not name line %d: %s" % (case, line, body[:200])))
        elif name and name not in body:
            bad.append(violation(req, "the %s diagnostic does not name %r" % (case, name)))
    return bad


def check_req_005(obs: dict) -> list[str]:
    req, bad = "REQ-005", []
    before, after = obs["before"], obs["after"]
    if not after.get("present"):
        bad.append(violation(req, "execute_code is no longer registered"))
    elif before != after:
        bad.append(violation(req, "execute_code's registration changed (handler or schema)"))
    if "execute_code" in obs["ctx_tools"] or obs["override_attempts"]:
        bad.append(violation(req, "the plugin registers or overrides tools: %s" % obs["override_attempts"]))
    if obs["hook_blocks"]:
        bad.append(violation(req, "a codemode hook blocks execute_code: %s" % obs["hook_blocks"]))
    return bad


def check_req_006(obs: dict) -> list[str]:
    req, bad = "REQ-006", []
    names = qualified(obs["all_tools"])
    if not names:
        return [violation(req, "ALL_TOOLS is not a list of tool names: %r" % (obs["all_tools"],))]
    missing = [n for n in obs["expected"] if n not in names]
    if missing:
        bad.append(violation(req, "session tools missing from the SDK: %s" % missing[:10]))
    stopped = [n for n in names if n.startswith("tools.") and n.split(".", 1)[1] in STOP_SHORT]
    if stopped:
        bad.append(violation(req, "stop-listed tools are in the SDK: %s" % stopped))
    for qname, params in obs["typed_params"].items():
        stub, short = obs["describe"].get(qname) or "", qname.rsplit(".", 1)[1]
        if "async def %s(" % short not in stub or any("%s: %s" % p not in stub for p in params):
            bad.append(violation(req, "%s has no typed async stub with %s: %r" % (qname, params, stub[:200])))
    return bad


def check_req_007(obs: dict) -> list[str]:
    req, bad = "REQ-007", []
    for tool, out in obs["cases"].items():
        body = text(out)
        if "call it directly" not in body.lower() or tool not in body:
            bad.append(violation(req, "calling %s from code gave no 'call it directly' error: %s" % (tool, body[:200])))
        if tool in obs["dispatched"]:
            bad.append(violation(req, "%s was dispatched from code" % tool))
    return bad


def check_req_008(obs: dict) -> list[str]:
    req, bad, out = "REQ-008", [], obs["out"]
    if failed(out) or value(out) != obs["expected"]:
        bad.append(violation(req, "namespaced calls did not return parsed objects %r: %s"
                             % (obs["expected"], text(out)[:300])))
    for name in obs["tools_expected"]:
        if name not in obs["dispatched"]:
            bad.append(violation(req, "%s was not reached through its namespace" % name))
    if obs["command_calls"] != ["--brief"]:
        bad.append(violation(req, "commands.mb_status did not run the plugin command: %s" % obs["command_calls"]))
    return bad


def check_req_009(obs: dict) -> list[str]:
    req, bad, desc = "REQ-009", [], obs["description"] or ""
    if est_tokens(desc) > 3300:
        bad.append(violation(req, "the codemode description is %d tokens (budget about 3000)" % est_tokens(desc)))
    # tools the request already declares (direct) are left out; deferred and MCP tools are listed
    named = re.findall(r"(?m)^((?:tools|mcp)\.[\w.]+)\(", desc)
    if named != sorted(named):
        bad.append(violation(req, "the declared tools are not in name order: %s" % named[:5]))
    for name in obs["expect_listed"]:
        if name not in named:
            bad.append(violation(req, "%s (deferred or MCP) is not declared in the description" % name))
    for name in obs["expect_absent"]:
        if name in named:
            bad.append(violation(req, "%s is a direct tool already in the request but the description lists it" % name))
    target = obs["search_target"]
    if target not in qualified(obs["search"]):
        bad.append(violation(req, "search_tools(%r) did not find %s: %r" % (obs["keyword"], target, obs["search"])))
    if "async def" not in (obs["described"] or ""):
        bad.append(violation(req, "describe_tool(%r) gave no stub: %r" % (target, obs["described"])))
    if target not in qualified(obs["all_tools"]):
        bad.append(violation(req, "ALL_TOOLS does not hold %s" % target))
    return bad


def check_req_010(obs: dict) -> list[str]:
    req, bad = "REQ-010", []
    stub, name = obs["typed"] or "", obs["typed_name"]
    ret = stub_return(stub, name)
    if ret is None or ret.replace("typing.", "") in ("Any", "object", "dict", "Dict", "dict[str, Any]"):
        bad.append(violation(req, "the tool with a declared result schema returns %r, not a typed result" % ret))
    for field, types in obs["fields"]:
        if not any("%s: %s" % (field, t) in stub for t in types):
            bad.append(violation(req, "the result type does not declare %s as %s: %r" % (field, types[0], stub[:300])))
    return bad


def check_req_033(obs: dict) -> list[str]:
    req, bad = "REQ-033", []
    for case, (line, name) in obs["expect"].items():
        out, body = obs["cases"][case], text(obs["cases"][case])
        if not failed(out):
            bad.append(violation(req, "the %s script was not refused" % case))
        elif not names_line(out.get("error") or body, line) or name not in body:
            bad.append(violation(req, "the %s refusal does not name %r on line %d: %s" % (case, name, line, body[:200])))
        if obs["dispatched"][case]:
            bad.append(violation(req, "the %s script ran %d nested calls before the refusal"
                                 % (case, obs["dispatched"][case])))
    return bad
