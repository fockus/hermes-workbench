"""Pure checks REQ-011..REQ-019, REQ-032, REQ-034 (dispatch, results, limits, resume)."""

from __future__ import annotations

import re

from cm_contract_support import est_tokens, failed, names_line, one_line, text, value, violation

TIMEOUT_RE = re.compile(r"(?i)time\s*limit|timed?\s*out|timeout")
RENEW_RE = re.compile(r"(?i)repl.{0,60}(fresh|new|renew|reset|restart)|(fresh|new|renew|reset|restart).{0,60}repl")


def check_req_011(obs: dict) -> list[str]:
    req, bad = "REQ-011", []
    if failed(obs["out"]) or not obs["order_ok"]:
        bad.append(violation(req, "the gathered results are not in gather order: %s" % text(obs["out"])[:200]))
    peak, cap = obs["peak"], obs["cap"]
    if peak > cap:
        bad.append(violation(req, "%d nested calls ran at once (cap %d)" % (peak, cap)))
    elif peak < min(cap, 4):
        bad.append(violation(req, "gathered reads ran %d at once, not in parallel up to %d" % (peak, cap)))
    spans = sorted(obs["patch_intervals"])
    if len(spans) != 2:
        bad.append(violation(req, "the two patches ran %d times" % len(spans)))
    elif spans[1][0] < spans[0][1]:
        bad.append(violation(req, "two patches to the same file overlapped"))
    return bad


def check_req_012(obs: dict) -> list[str]:
    req, bad = "REQ-012", []
    hooked = [name for name, _ in obs["hooked"]]
    for name in sorted(set(obs["executed"])):
        if hooked.count(name) < obs["executed"].count(name):
            bad.append(violation(req, "%s ran %d times but pre_tool_call saw it %d times"
                                 % (name, obs["executed"].count(name), hooked.count(name))))
    sessions = {sid for _, sid in obs["hooked"]}
    if obs["hooked"] and sessions != {obs["session"]}:
        bad.append(violation(req, "nested calls carried session ids %s, not %s" % (sessions, obs["session"])))
    if not obs["executed"]:
        bad.append(violation(req, "no nested call ran: %s" % text(obs["out"])[:200]))
    if not obs["transformed_seen"]:
        bad.append(violation(req, "transform_tool_result did not apply to the nested result"))
    return bad


def check_req_013(obs: dict) -> list[str]:
    req, bad, body = "REQ-013", [], text(obs["out"])
    if obs["deny_text"] not in body:
        bad.append(violation(req, "the approval denial did not reach the script as an error: %s" % body[:200]))
    if TIMEOUT_RE.search(body):
        bad.append(violation(req, "the approval wait counted toward the script time limit: %s" % body[:200]))
    if obs["write_executed"]:
        bad.append(violation(req, "the denied write ran"))
    return bad


def check_req_014(obs: dict) -> list[str]:
    req, bad, ok, fail = "REQ-014", [], obs["ok"], obs["fail"]
    for label, out in (("success", ok), ("failure", fail)):
        if not out["shape_ok"]:
            bad.append(violation(req, "the %s output is not the ScriptResult object: %s" % (label, text(out)[:200])))
        if not one_line(out.get("metrics")):
            bad.append(violation(req, "the %s output has no single metrics line: %r" % (label, out.get("metrics"))))
    if failed(ok) or value(ok) != obs["ok_expected"] or obs["ok_print"] not in (ok.get("logs") or ""):
        bad.append(violation(req, "the result or print output is missing: %s" % text(ok)[:200]))
    err = fail.get("error") or ""
    if not names_line(err, obs["fail_line"]):
        bad.append(violation(req, "the failure has no diagnostic for line %d: %r" % (obs["fail_line"], err[:200])))
    if any(name not in err for name in obs["fail_names"]):
        bad.append(violation(req, "the failure does not list the started nested calls %s" % obs["fail_names"]))
    if obs["tool_error"] not in err:
        bad.append(violation(req, "the failure does not carry the tool error text"))
    return bad


def check_req_015(obs: dict) -> list[str]:
    req, bad, out = "REQ-015", [], obs["out"]
    for field, cap, head, tail, middle in (("result_json", 11000, *obs["result_marks"]),
                                           ("logs", 2200, *obs["log_marks"])):
        kept = out.get(field) or ""
        if est_tokens(kept) > cap:
            bad.append(violation(req, "%s keeps %d tokens in context" % (field, est_tokens(kept))))
        if head not in kept or tail not in kept or middle in kept:
            bad.append(violation(req, "%s does not keep head and tail of the cut text" % field))
    paths = out.get("spill_paths") or []
    files = obs["files"]
    if not paths or any(p not in text(out) for p in paths):
        bad.append(violation(req, "no spill path rides in the result"))
    for f in files:
        if f["mode"] != 0o600 or not f["path"].startswith(obs["session_dir"]):
            bad.append(violation(req, "spill file %s is mode %o outside %s" % (f["path"], f["mode"], obs["session_dir"])))
    full = "".join(f["text"] for f in files)
    if obs["result_marks"][2] not in full or obs["log_marks"][2] not in full:
        bad.append(violation(req, "the spill files do not hold the full result and log"))
    if not set(paths) <= set(obs["written_paths"]):
        bad.append(violation(req, "spill files were not written through the shared spill.write"))
    return bad


def check_req_016(obs: dict) -> list[str]:
    req, bad = "REQ-016", []
    if failed(obs["out"]) or value(obs["out"]) != obs["expected"]:
        bad.append(violation(req, "the script result is wrong: %s" % text(obs["out"])[:200]))
    leaks = [m for m in obs["markers"] if m in text(obs["out"]) or any(m in t for t in obs["side_texts"])]
    if leaks:
        bad.append(violation(req, "raw nested results reached the context: %s" % leaks[:3]))
    return bad


def check_req_017(obs: dict) -> list[str]:
    req, bad = "REQ-017", []
    if failed(obs["first"]) or value(obs["second"]) != "42":
        bad.append(violation(req, "variables, imports or functions were not kept: %s" % text(obs["second"])[:200]))
    other = obs["other_session"]
    if not failed(other) or obs["var"] not in (other.get("error") or ""):
        bad.append(violation(req, "another session saw this session's REPL: %s" % text(other)[:200]))
    outs = obs["renew"]
    warned = [i for i, out in enumerate(outs) if RENEW_RE.search(text(out))]
    if not warned:
        bad.append(violation(req, "no fresh-REPL warning after the suspension budget ran out"))
    else:
        kept = any(value(out) == 1 for out in outs[: warned[0]])
        lost = any(failed(out) and obs["budget_var"] in (out.get("error") or "") for out in outs[warned[0]:])
        if not kept or not lost:
            bad.append(violation(req, "the REPL was not renewed after its budget (kept=%s, renewed=%s)" % (kept, lost)))
    return bad


def check_req_032(obs: dict) -> list[str]:
    req, bad, token = "REQ-032", [], obs["token"]
    leaked = [i for i, out in enumerate(obs["outs"]) if token in text(out)]
    if leaked or any(token in t for t in obs["spill_texts"]):
        bad.append(violation(req, "the secret reached output %s or a spill file" % leaked))
    if not all(obs["marker"] in text(out) for out in obs["outs"]):
        bad.append(violation(req, "output around the secret was dropped instead of masked"))
    return bad


def check_req_018(obs: dict) -> list[str]:
    req, bad = "REQ-018", []
    timed = obs["lowered_time"]
    if not failed(timed["out"]) or timed["elapsed"] > 15:
        bad.append(violation(req, "a `seconds=1` pragma did not stop a busy loop (%.1fs)" % timed["elapsed"]))
    if failed(obs["tool_wait"]) or value(obs["tool_wait"]) != 2:
        bad.append(violation(req, "time awaiting tools counted toward the limit: %s" % text(obs["tool_wait"])[:200]))
    if obs["calls_pragma"]["executed"] != 5 or not failed(obs["calls_pragma"]["out"]):
        bad.append(violation(req, "a `calls=5` pragma let %d nested calls run" % obs["calls_pragma"]["executed"]))
    if obs["default_calls"] != 100:
        bad.append(violation(req, "the default call limit let %d nested calls run, not 100" % obs["default_calls"]))
    if not failed(obs["memory"]) or "memory" not in text(obs["memory"]).lower():
        bad.append(violation(req, "a 300 MiB allocation was not stopped by the memory limit: %s"
                             % text(obs["memory"])[:200]))
    conc = obs["concurrent"]
    if failed(conc["first"]) or value(conc["first"]) != 7:
        bad.append(violation(req, "the first concurrent script lost its session REPL: %s" % text(conc["first"])[:200]))
    if not conc["second_ran"]:
        bad.append(violation(req, "a second concurrent script of the session did not run"))
    stateless = conc["stateless"]
    if not failed(stateless) or obs["var"] not in (stateless.get("error") or ""):
        bad.append(violation(req, "the concurrent script saw the session REPL: %s" % text(stateless)[:200]))
    if conc["third_overlapped"]:
        bad.append(violation(req, "a third script ran while two scripts of the session were running"))
    return bad


def check_req_019(obs: dict) -> list[str]:
    req, bad = "REQ-019", []
    calls = obs["calls"]
    body = text(calls["out"])
    if calls["executed"] != 100 or not failed(calls["out"]):
        bad.append(violation(req, "the call limit did not stop the script at 100 (%d ran)" % calls["executed"]))
    if "100" not in body or "split" not in body.lower():
        bad.append(violation(req, "the call-limit stop reports neither what ran nor a split suggestion: %s" % body[:300]))
    loop = text(obs["loop"])
    if not failed(obs["loop"]) or "split" not in loop.lower() or not TIMEOUT_RE.search(loop):
        bad.append(violation(req, "the time-limit stop has no time-limit error with a split suggestion: %s" % loop[:300]))
    return bad


def check_req_034(obs: dict) -> list[str]:
    req, bad, human, body = "REQ-034", [], obs["human"], text(obs["human"])
    if not failed(human) or human.get("result_json") is not None:
        bad.append(violation(req, "the script went on after the user refused a call: %s" % body[:200]))
    if "the user refused" not in body or "ask the user" not in body.lower():
        bad.append(violation(req, "the error does not say the user refused and to ask the user: %s" % body[:200]))
    if obs["ran"] != obs["commands"][:2]:
        bad.append(violation(req, "a nested call after the refusal started: %s" % obs["ran"]))
    if failed(obs["hooked"]) or value(obs["hooked"]) != "after" or obs["hooked_ran"]:
        bad.append(violation(req, "a hook block was not an error the script could handle: %s" % text(obs["hooked"])[:200]))
    return bad
