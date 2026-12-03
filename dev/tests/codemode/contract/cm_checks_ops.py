"""Pure checks REQ-027..REQ-031 and REQ-035 (bulk, eval and rollout gate, ultracode API, child agents)."""

from __future__ import annotations

import math
import statistics

from cm_contract_support import failed, text, value, violation

CATEGORIES = ("confirmed", "verify_failed", "unknown", "not_processed")


def partition(result: object, req: str) -> tuple[dict, list[str]]:
    if not isinstance(result, dict) or any(not isinstance(result.get(c), list) for c in CATEGORIES):
        return {}, [violation(req, "bulk did not return the four outcome lists: %r" % (result,))]
    return {c: list(result[c]) for c in CATEGORIES}, []


def check_req_027(obs: dict) -> list[str]:
    req = "REQ-027"
    cats, bad = partition(obs["result"], req)
    if bad:
        return bad
    placed = [k for c in CATEGORIES for k in cats[c]]
    if sorted(placed) != sorted(obs["ids"]):
        bad.append(violation(req, "items are not each in exactly one category: %s" % cats))
    order, changed = obs["ids"], obs["changed_id"]
    cut = order.index(changed)
    if any(k not in cats["confirmed"] for k in order[:cut]):
        bad.append(violation(req, "items written before the unexpected change are not confirmed"))
    if changed in cats["confirmed"] or any(k not in cats["not_processed"] for k in order[cut + 1:]):
        bad.append(violation(req, "the batch did not stop at the unexpected change"))
    if obs["extra_id"] in placed or obs["extra_written"]:
        bad.append(violation(req, "an item added during the run was processed (list not frozen)"))
    keys = [k for k in obs["retry_keys"].values()]
    if len(set(keys)) != len(keys) or not keys:
        bad.append(violation(req, "retry keys are not derived per item: %s" % keys[:5]))
    if not obs["result"].get("journal"):
        bad.append(violation(req, "bulk keeps no journal"))
    return bad


def check_req_028(obs: dict) -> list[str]:
    req, lost = "REQ-028", obs["lost_id"]
    first, bad = partition(obs["first"], req)
    second, bad2 = partition(obs["second"], req)
    if bad or bad2:
        return bad + bad2
    if lost not in first["unknown"]:
        bad.append(violation(req, "the lost response did not mark the item unknown: %s" % first))
    if obs["writes"].get(lost) != 1:
        bad.append(violation(req, "the item with the lost response was written %s times" % obs["writes"].get(lost)))
    if lost not in second["confirmed"]:
        bad.append(violation(req, "the retry did not re-read and confirm the item: %s" % second))
    return bad


def _quantile_ok(got: object, data: list[float], q: float) -> bool:
    xs = sorted(data)
    if not isinstance(got, (int, float)) or not xs:
        return False
    rank = xs[max(0, math.ceil(q * len(xs)) - 1)]
    pos = (len(xs) - 1) * q
    lo, hi = xs[math.floor(pos)], xs[math.ceil(pos)]
    linear = lo + (hi - lo) * (pos - math.floor(pos))
    candidates = [rank, linear]
    if len(xs) > 1:
        candidates += statistics.quantiles(xs, n=100, method="inclusive")[round(q * 100) - 1:round(q * 100)]
    return any(abs(got - c) < 1e-6 for c in candidates)


def check_req_029(obs: dict) -> list[str]:
    req, bad = "REQ-029", []
    if not obs["cli_has_eval"]:
        bad.append(violation(req, "`hermes codemode eval` is not a registered command"))
    runs = obs["runs"]
    for task in obs["tasks"]:
        seq = [mode for tid, mode in runs if tid == task]
        if sorted(seq) != sorted(["direct", "on"] * 3):
            bad.append(violation(req, "task %s ran %s, not three times in each mode" % (task, seq)))
            continue
        firsts = {seq[i] for i in range(0, 6, 2)}
        if firsts != {"direct", "on"}:
            bad.append(violation(req, "task %s did not alternate the mode order: %s" % (task, seq)))
    report = obs["report"]
    for cls, modes in obs["expected"].items():
        for mode, exp in modes.items():
            got = ((report or {}).get("classes") or {}).get(cls, {}).get(mode)
            if not isinstance(got, dict):
                bad.append(violation(req, "the report has no %s/%s metrics" % (cls, mode)))
                continue
            for key in ("accepted_rate", "cost_per_accepted"):
                if not isinstance(got.get(key), (int, float)) or abs(got[key] - exp[key]) > 1e-6:
                    bad.append(violation(req, "%s/%s %s is %r, expected %r" % (cls, mode, key, got.get(key), exp[key])))
            for key in ("fresh_input_tokens", "cached_input_tokens", "calls"):
                if got.get(key) not in (exp[key], exp[key] * exp["runs"]):
                    bad.append(violation(req, "%s/%s %s is %r" % (cls, mode, key, got.get(key))))
            for key, q in (("p50_seconds", 0.5), ("p95_seconds", 0.95)):
                if not _quantile_ok(got.get(key), exp["seconds"], q):
                    bad.append(violation(req, "%s/%s %s is %r for %s" % (cls, mode, key, got.get(key), exp["seconds"])))
    return bad


def check_req_030(obs: dict) -> list[str]:
    req, bad = "REQ-030", []
    if obs["pass"] is not True:
        bad.append(violation(req, "the gate did not pass at -40%% input tokens, same accepted rate: %r" % obs["pass"]))
    for case in ("fail_tokens", "fail_accept", "fail_short_cost"):
        if obs[case] is not False:
            bad.append(violation(req, "the gate passed in the %s case" % case))
    return bad


def check_req_031(obs: dict) -> list[str]:
    req, bad = "REQ-031", []
    if obs["available"] is not True or obs["available_missing"] is not False:
        bad.append(violation(req, "available() is %r with the dependency and %r without it"
                             % (obs["available"], obs["available_missing"])))
    if obs["raised"] != 150:
        bad.append(violation(req, "run_limits(…, 900, 200) let %d of 150 calls run" % obs["raised"]))
    if obs["other"] != 100:
        bad.append(violation(req, "run_limits leaked to another session (%d calls ran)" % obs["other"]))
    if not failed(obs["fast"]["out"]) or obs["fast"]["elapsed"] > 15:
        bad.append(violation(req, "run_limits(…, 1, …) did not stop a busy loop (%.1fs)" % obs["fast"]["elapsed"]))
    return bad


def check_req_035(obs: dict) -> list[str]:
    req, bad = "REQ-035", []
    if obs["codemode_toolset"] not in obs["child_toolsets"]:
        bad.append(violation(req, "child agents do not get the codemode toolset: %s" % obs["child_toolsets"]))
    if "codemode" not in obs["child_defs"]:
        bad.append(violation(req, "the child's tool definitions lack codemode"))
    if failed(obs["child_out"]) or value(obs["child_out"]) != 3:
        bad.append(violation(req, "codemode does not run for a child session: %s" % text(obs["child_out"])[:200]))
    return bad
