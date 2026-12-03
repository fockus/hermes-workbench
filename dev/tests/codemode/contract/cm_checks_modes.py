"""Pure checks REQ-020..REQ-026 and REQ-036 (prompt rule, on mode, exposure map, only mode, patch, filter)."""

from __future__ import annotations

import re

from cm_contract_support import failed, qualified, text, value, violation

PROMPT_RULES = (
    ("two or more independent calls", r"(?i)\b(two|2|multiple|several)\b[^.\n]{0,60}\bcalls?\b"),
    ("any loop", r"(?i)\bloops?\b"),
    ("filtering large output", r"(?i)\bfilter"),
    ("single calls direct", r"(?i)\bsingle\b[^.\n]{0,80}\bdirect"),
    ("loops of writes through bulk", r"(?i)\bbulk\b"),
)


def check_req_020(obs: dict) -> list[str]:
    req = "REQ-020"
    sections = [s for s in obs["sections"] if "codemode" in s or "code mode" in s.lower()]
    if not sections:
        return [violation(req, "no system prompt section about codemode is registered")]
    body = "\n".join(sections)
    return [violation(req, "the prompt section lacks the rule: %s" % label)
            for label, pattern in PROMPT_RULES if not re.search(pattern, body)]


def doctor_mode(doctor: str) -> str | None:
    m = re.search(r"(?im)^\s*mode:\s*([a-z]+)\b", doctor or "")
    return m.group(1).lower() if m else None


def check_req_021(obs: dict) -> list[str]:
    req, bad = "REQ-021", []
    if doctor_mode(obs["doctor"]) != "on":
        bad.append(violation(req, "the default mode is not on: doctor says %r" % doctor_mode(obs["doctor"])))
    if "codemode" not in obs["registered"] or "codemode" not in obs["assembled"]:
        bad.append(violation(req, "on mode does not declare the codemode tool to the model (declared: %d tools)"
                             % len(obs["assembled"])))
    removed = sorted(set(obs["registry_before"]) - set(obs["registry_after"]))
    if removed:
        bad.append(violation(req, "on mode removed declared tools: %s" % removed[:10]))
    if "tools.%s" % obs["deferred_tool"] not in qualified(obs["all_tools"]):
        bad.append(violation(req, "the deferred tool %s is not reachable from code" % obs["deferred_tool"]))
    return bad


def check_req_022(obs: dict) -> list[str]:
    req, bad = "REQ-022", []
    lines = [ln for ln in (obs["doctor"] or "").splitlines() if "tools.tool_search.defer" in ln]
    line = lines[0] if lines else ""
    if not line or any(t not in line for t in obs["defer_expected"]) or any(t in line for t in obs["not_deferred"]):
        bad.append(violation(req, "doctor does not print the defer setting for %s: %r"
                             % (obs["defer_expected"], line or (obs["doctor"] or "")[:300])))
    if obs["config_before"] != obs["config_after"]:
        bad.append(violation(req, "the Hermes configuration file was written"))
    if "tools.%s" % obs["code_tool"] not in qualified(obs["all_tools"]):
        bad.append(violation(req, "the tool mapped to code is not in the SDK"))
    return bad


def check_req_026(obs: dict) -> list[str]:
    req, bad = "REQ-026", []
    if not (obs["before"] == obs["after_mcp"] == obs["after_run"]):
        bad.append(violation(req, "the codemode description changed when an MCP tool was added"))
    if failed(obs["new_tool_out"]) or value(obs["new_tool_out"]) != obs["new_tool_expected"]:
        bad.append(violation(req, "the tool added mid-session is not callable from code: %s"
                             % text(obs["new_tool_out"])[:200]))
    if obs["new_tool"] not in qualified(obs["search"]):
        bad.append(violation(req, "search_tools does not find the tool added mid-session"))
    return bad


def check_req_023(obs: dict) -> list[str]:
    req, bad, names = "REQ-023", [], obs["only_list"]
    if "codemode" not in names:
        bad.append(violation(req, "only mode does not offer codemode: %s" % names[:20]))
    shown = [n for n in obs["code_names"] if n in names]
    if shown:
        bad.append(violation(req, "only mode still declares tools reachable from code: %s" % shown))
    hidden = [n for n in obs["direct_names"] if n in obs["base_list"] and n not in names]
    if hidden:
        bad.append(violation(req, "only mode hid direct-only tools: %s" % hidden))
    return bad


def check_req_024(obs: dict) -> list[str]:
    req, bad = "REQ-024", []
    if not obs["changed_files"]:
        bad.append(violation(req, "`hermes codemode patch` changed no Hermes file"))
    if obs["after_first"] != obs["after_second"]:
        bad.append(violation(req, "a second patch run changed the files again"))
    if not obs["backup_found"]:
        bad.append(violation(req, "no backup holds the original bytes of %s" % obs["changed_files"]))
    if not obs["mismatch_refused"] or not obs["mismatch_unchanged"]:
        bad.append(violation(req, "a different Hermes version was patched (refused=%s, unchanged=%s)"
                             % (obs["mismatch_refused"], obs["mismatch_unchanged"])))
    if not obs["live_unchanged"]:
        bad.append(violation(req, "the installed Hermes was modified"))
    if not obs["cli_has_patch"]:
        bad.append(violation(req, "`hermes codemode patch` is not a registered command"))
    return bad


def check_req_025(obs: dict) -> list[str]:
    req, bad = "REQ-025", []
    if "codemode" not in obs["registered"] or doctor_mode(obs["doctor"]) != "on":
        bad.append(violation(req, "only mode without the patch did not fall back to on (doctor: %r)"
                             % doctor_mode(obs["doctor"])))
    if "hermes codemode patch" not in obs["warnings"]:
        bad.append(violation(req, "no session warning names `hermes codemode patch`"))
    if obs["removed"]:
        bad.append(violation(req, "declared tools were hidden without the patch: %s" % obs["removed"][:10]))
    return bad


def check_req_036(obs: dict) -> list[str]:
    req, bad, target = "REQ-036", [], obs["target"]
    if target in obs["list_a"] or target in obs["catalog_a"]:
        bad.append(violation(req, "the filter did not remove %s from the tool list and raw catalog" % target))
    if re.search(r"\b%s\b" % re.escape(target), obs["search_a"] or ""):
        bad.append(violation(req, "tool_search still returns the filtered %s" % target))
    if obs["list_a_again"] != obs["list_a"]:
        bad.append(violation(req, "the session's tool list changed between requests"))
    if target not in obs["list_b"] or target not in obs["catalog_b"]:
        bad.append(violation(req, "the filter leaked into another session"))
    return bad
