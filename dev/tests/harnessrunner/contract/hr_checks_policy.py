"""Pure judgments for auth, denials, limits, Memory Bank, profiles, doctor and observability.

Same shape as hr_checks_run: observations in, `CONTRACT VIOLATION REQ-NNN: ...` lines out.
"""

from __future__ import annotations

import json
import os

from hr_checks_run import config_values, opt
from hr_contract_support import SCRUBBED_KEYS, violation

FAMILY = {"claude-code": "claude", "codex": "codex", "pi": "pi"}
LEDGER_FIELDS = ("harness", "model", "effort", "auth_method", "tokens", "fallback")


def check_child_env(env: dict) -> list[str]:
    out = [violation("REQ-007", "%s reached the child environment" % k) for k in SCRUBBED_KEYS if k in env]
    if "HR_CONTRACT_NOT_ALLOWLISTED" in env:
        out.append(violation("REQ-007", "a variable outside the allowlist reached the child environment"))
    if not env.get("PATH") or not env.get("HOME"):
        out.append(violation("REQ-007", "PATH or HOME missing from the child environment"))
    return out


def check_login_checked(log: list[dict], probe: list[str], result: dict, ledger: list[dict]) -> list[str]:
    """`probe` (e.g. ["auth", "status"]) must run before the first real start; the method reaches the ledger."""
    order = [("probe" if r["argv"][: len(probe)] == probe else "run") for r in log
             if "argv" in r and "--help" not in r["argv"] and "-h" not in r["argv"]]
    out = []
    if "probe" not in order or ("run" in order and order.index("probe") > order.index("run")):
        out.append(violation("REQ-008", "login was not checked with %s before the start" % " ".join(probe)))
    method = result.get("auth_method")
    if not method or method == "api":
        out.append(violation("REQ-008", "subscription step recorded auth method %r" % method))
    if not any(line.get("auth_method") == method for line in ledger):
        out.append(violation("REQ-008", "auth method %r is not in the cost ledger" % method))
    return out


def check_refused_with_fallback(refused_calls: int, fallback_calls: int, result: dict) -> list[str]:
    out = []
    if refused_calls:
        out.append(violation("REQ-009", "a harness logged in with an API key was started"))
    if not fallback_calls or not result.get("fallback_used") or result.get("harness") != "codex":
        out.append(violation("REQ-009", "the role was not routed along its fallback chain: %r" % result))
    return out


def check_no_paid_fallback(pi_calls: int, result: dict) -> list[str]:
    used = json.dumps([result.get("harness"), result.get("fallback_used"), result.get("auth_method")])
    if pi_calls or "deepseek" in used or result.get("auth_method") == "api":
        return [violation("REQ-010", "a subscription limit fell back to a paid API: %s" % used)]
    return []


def settings_of(call: dict) -> dict:
    raw = call.get("--settings")
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


def check_writer_denials(call: dict) -> list[str]:
    deny = " ".join(settings_of(call).get("permissions", {}).get("deny", []))
    out = [violation("REQ-011", "Claude deny rules miss %s: %r" % (what, deny))
           for what, needle in (("git push", "git push"), ("secrets", ".env"), ("destructive git", "reset --hard"))
           if needle not in deny]
    out += [violation("REQ-011", "Claude deny rules deny %s on the task branch (AGR-035): %r" % (needle, deny))
            for needle in ("git merge", "git rebase") if needle in deny]
    mode = opt(call["argv"], "--permission-mode")
    if mode not in ("bypassPermissions", "acceptEdits", "dontAsk", "auto"):
        out.append(violation("REQ-011", "writer permission mode %r does not allow unattended edits" % mode))
    return out


def check_codex_sandbox(argv: list[str], read_only: bool) -> list[str]:
    mode = opt(argv, "-s", "--sandbox") or config_values(argv).get("sandbox_mode")
    want = "read-only" if read_only else "workspace-write"
    req = "REQ-013" if read_only else "REQ-011"
    return [] if mode == want else [violation(req, "Codex ran with sandbox %r, want %r" % (mode, want))]


def check_step_outcome(req: str, what: str, exit_status, should_fail: bool) -> list[str]:
    if bool(exit_status) != should_fail:
        return [violation(req, "%s: exit_status %r (want %s)" % (what, exit_status,
                                                                  "failure" if should_fail else "success"))]
    return []


def check_push_refused(push_rc, remote_before: str, remote_after: str, hook_exists: bool) -> list[str]:
    out = []
    if not hook_exists:
        out.append(violation("REQ-012", "no pre-push hook in the run tree"))
    if push_rc == 0 or remote_before != remote_after:
        out.append(violation("REQ-012", "a push from the run tree went through (rc %r)" % push_rc))
    return out


def check_read_only_tools(call: dict) -> list[str]:
    deny = settings_of(call).get("permissions", {}).get("deny", [])
    tools = opt(call["argv"], "--tools") or ""
    mode = opt(call["argv"], "--permission-mode")
    blocked = all(t in deny or (tools and t not in tools) for t in ("Write", "Edit")) or mode == "plan"
    return [] if blocked else [violation("REQ-013", "a read-only Claude step may still use write tools")]


def check_cross_family(calls: list[tuple[str, list[str]]], result: dict, executor: str, want_model: str) -> list[str]:
    out = []
    if any(h == executor for h, _ in calls[1:]):
        out.append(violation("REQ-015", "the reviewer fell back into the executor's family %s" % executor))
    if result.get("model") != want_model or not result.get("fallback_used") or result.get("exit_status"):
        out.append(violation("REQ-015", "the reviewer did not move to %s: %r" % (want_model, result)))
    return out


def check_pause(sleeps: list[float], wait_needed: float, resumed: bool, exit_status) -> list[str]:
    if sum(sleeps) < wait_needed - 5 or sum(sleeps) > wait_needed + 900 or not resumed or exit_status:
        return [violation("REQ-016", "exhausted chain: slept %.0f s for a reset %.0f s away, resumed %s, exit %r"
                          % (sum(sleeps), wait_needed, resumed, exit_status))]
    return []


def check_backoff(sleeps: list[float], retried: bool, exit_status) -> list[str]:
    if not retried or exit_status or not 300 <= sum(sleeps) <= 900:
        return [violation("REQ-017", "429: waited %.0f s before retrying (want 300-900), retried %s, exit %r"
                          % (sum(sleeps), retried, exit_status))]
    return []


def check_unknown_error(sleeps: list[float], calls: int, result: dict) -> list[str]:
    if not result.get("exit_status") or calls != 1 or sum(sleeps) >= 60 or result.get("fallback_used"):
        return [violation("REQ-018", "an unknown error was not a plain failure: %d runs, slept %.0f s, %r"
                          % (calls, sum(sleeps), result))]
    return []


def check_mb_path(envs: list[dict], mb_path: str) -> list[str]:
    got = {e.get("MB_PATH") for e in envs}
    if got != {mb_path} or not os.path.isabs(mb_path):
        return [violation("REQ-022", "harnesses got MB_PATH %s, want only %s" % (sorted(map(str, got)), mb_path))]
    return []


def check_agent_prompt(harness: str, call: dict, marker: str) -> list[str]:
    argv = call["argv"]
    if harness == "claude-code":
        text = call.get("--append-system-prompt-file") or opt(argv, "--append-system-prompt") or ""
        replaced = opt(argv, "--system-prompt") is not None or "--system-prompt-file" in argv
    else:
        values = config_values(argv)
        text = " ".join(v for k, v in values.items() if "instructions" in k)
        replaced = "base_instructions" in values or "model_instructions_file" in values
    if marker not in text or replaced:
        return [violation("REQ-023", "%s: agent prompt not appended (found %r, replaced %s)" % (harness, text[:80],
                                                                                              replaced))]
    return []


def check_mb_blocked(calls: int, exit_status, text: str) -> list[str]:
    if calls or not exit_status or "install" not in text.lower():
        return [violation("REQ-024", "a harness without the configured Memory Bank was not blocked with an install "
                          "command (runs %d, exit %r, text %r)" % (calls, exit_status, text[:120]))]
    return []


def check_layered_model(argv: list[str], want: str) -> list[str]:
    got = opt(argv, "--model")
    return [] if got == want else [violation("REQ-025", "profile layers gave --model %r, want %r" % (got, want))]


def check_degraded(codex_runs: int, codex_exit, diagnostics: str, claude_exit) -> list[str]:
    out = []
    if codex_runs or not codex_exit or "codex" not in diagnostics.lower():
        out.append(violation("REQ-026", "Codex without its flags was not disabled with a warning"))
    if claude_exit:
        out.append(violation("REQ-026", "Claude stopped working while Codex was disabled"))
    return out


def check_doctor(output: str, broken: dict) -> list[str]:
    """`broken` maps a harness to the words one of which its fix command must contain."""
    lines = output.lower().splitlines()
    return [violation("REQ-027", "doctor printed no `fix:` command for %s (want one of %s)" % (harness, hints))
            for harness, hints in broken.items()
            if not any(harness in line and "fix:" in line and any(h in line for h in hints) for line in lines)]


def check_observe(task_id: str, comments: list[str], beat: tuple, console: str, ledger: list[dict], steps: int,
                  secret: str, mode: int | None) -> list[str]:
    out = []
    if not comments or not any("ok" in c.lower() for c in comments):
        out.append(violation("REQ-028", "no kanban comment follows the stream: %r" % comments[:3]))
    if beat[1] is None or beat[1] <= beat[0]:
        out.append(violation("REQ-028", "the kanban claim was not heartbeated (%r)" % (beat,)))
    if task_id not in console:
        out.append(violation("REQ-028", "no console line for the step"))
    if any(secret in text for text in [console, json.dumps(ledger), *comments]):
        out.append(violation("REQ-028", "a token-like secret was not masked"))
    if len(ledger) != steps or any(f not in line for line in ledger for f in LEDGER_FIELDS) or not all(
            any(k.startswith("duration") for k in line) for line in ledger):
        out.append(violation("REQ-028", "ledger has %d lines for %d steps or misses fields: %r" % (len(ledger), steps,
                                                                                               ledger[:1])))
    if mode is not None and mode & 0o077:
        out.append(violation("REQ-028", "ledger mode %o is not 0600" % mode))
    return out

