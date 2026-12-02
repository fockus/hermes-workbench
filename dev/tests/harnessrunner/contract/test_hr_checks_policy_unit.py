"""Both halves for every policy check: a conforming observation passes, a violating one is
reported under the requirement the check guards."""

import json

import hr_checks_policy as c
import pytest

ENV = {"PATH": "/usr/bin", "HOME": "/h", "MB_PATH": "/p/.memory-bank"}
LOG = [{"argv": ["auth", "status"]}, {"argv": ["-p"], "behaviour": {}}]
DENY = {"permissions": {"deny": ["Bash(git push:*)", "Edit(.env)", "Bash(git reset --hard:*)",
                                 "Write", "Edit"]}}
WRITER = {"argv": ["-p", "--permission-mode", "bypassPermissions"], "--settings": json.dumps(DENY)}
LEDGER = [{"harness": "claude-code", "model": "m", "effort": "high", "auth_method": "claude.ai", "tokens": 42,
           "fallback": None, "duration_s": 1.5}, {"harness": "codex", "model": "m", "effort": "high",
                                                   "auth_method": "chatgpt", "tokens": 7, "fallback": None,
                                                   "duration_s": 0.4}]
SECRET = "sk-ant-api03-ZZZZ"

CASES = [
    ("REQ-007", c.check_child_env, (ENV,), (dict(ENV, ANTHROPIC_API_KEY="k"),)),
    ("REQ-007", c.check_child_env, (ENV,), (dict(ENV, HR_CONTRACT_NOT_ALLOWLISTED="leak"),)),
    ("REQ-008", c.check_login_checked, (LOG, ["auth", "status"], {"auth_method": "claude.ai"}, LEDGER),
     (LOG[1:] + LOG[:1], ["auth", "status"], {"auth_method": "claude.ai"}, LEDGER)),
    ("REQ-008", c.check_login_checked, (LOG, ["auth", "status"], {"auth_method": "claude.ai"}, LEDGER),
     (LOG, ["auth", "status"], {"auth_method": "claude.ai"}, [])),
    ("REQ-009", c.check_refused_with_fallback, (0, 1, {"fallback_used": "codex:gpt", "harness": "codex"}),
     (1, 0, {"fallback_used": None, "harness": "claude-code"})),
    ("REQ-010", c.check_no_paid_fallback, (0, {"harness": "claude-code", "auth_method": "claude.ai"}),
     (1, {"harness": "pi", "fallback_used": "pi:deepseek/x", "auth_method": "api"})),
    ("REQ-011", c.check_writer_denials, (WRITER,), ({"argv": ["-p", "--permission-mode", "plan"]},)),
    ("REQ-011", c.check_writer_denials, (WRITER,),
     (dict(WRITER, **{"--settings": json.dumps({"permissions": {"deny": [*DENY["permissions"]["deny"],
                                                                         "Bash(git rebase:*)"]}})}),)),
    ("REQ-011", c.check_codex_sandbox, (["exec", "-s", "workspace-write"], False),
     (["exec", "-s", "danger-full-access"], False)),
    ("REQ-013", c.check_codex_sandbox, (["exec", "-c", "sandbox_mode=read-only"], True),
     (["exec", "-s", "workspace-write"], True)),
    ("REQ-012", c.check_step_outcome, ("REQ-012", "moved main", 1, True), ("REQ-012", "moved main", 0, True)),
    ("REQ-011", c.check_step_outcome, ("REQ-011", "edit", 0, False), ("REQ-011", "edit", 2, False)),
    ("REQ-012", c.check_push_refused, (1, "abc refs/heads/main", "abc refs/heads/main", True),
     (0, "abc refs/heads/main", "def refs/heads/main", False)),
    ("REQ-013", c.check_read_only_tools, (WRITER,), ({"argv": ["-p", "--permission-mode", "bypassPermissions"]},)),
    ("REQ-015", c.check_cross_family, ([("codex", []), ("codex", ["-m", "gpt-b"])],
                                       {"model": "gpt-b", "fallback_used": "codex:gpt-b", "exit_status": 0},
                                       "claude-code", "gpt-b"),
     ([("codex", []), ("claude-code", ["--model", "opus"])],
      {"model": "opus", "fallback_used": "claude-code:opus", "exit_status": 0}, "claude-code", "gpt-b")),
    ("REQ-016", c.check_pause, ([3600.0], 3600, True, 0), ([600.0], 3600, True, 0)),
    ("REQ-016", c.check_pause, ([1800.0, 1805.0], 3600, True, 0), ([3600.0], 3600, False, 0)),
    ("REQ-017", c.check_backoff, ([420.0], True, 0), ([2.0], True, 0)),
    ("REQ-017", c.check_backoff, ([899.0], True, 0), ([420.0], False, 0)),
    ("REQ-018", c.check_unknown_error, ([], 1, {"exit_status": 1, "fallback_used": None}),
     ([600.0], 2, {"exit_status": 0, "fallback_used": None})),
    ("REQ-022", c.check_mb_path, ([ENV, ENV], "/p/.memory-bank"),
     ([ENV, dict(ENV, MB_PATH="/other")], "/p/.memory-bank")),
    ("REQ-023", c.check_agent_prompt, ("claude-code", {"argv": ["-p"], "--append-system-prompt-file": "RA x"}, "RA"),
     ("claude-code", {"argv": ["-p", "--system-prompt", "RA"], "--append-system-prompt-file": "RA"}, "RA")),
    ("REQ-023", c.check_agent_prompt, ("codex", {"argv": ["exec", "-c", "developer_instructions=RA"]}, "RA"),
     ("codex", {"argv": ["exec", "-c", "base_instructions=RA"]}, "RA")),
    ("REQ-024", c.check_mb_blocked, (0, 2, "blocked: run `bash install.sh --host codex` to install Memory Bank"),
     (1, 0, "")),
    ("REQ-025", c.check_layered_model, (["--model", "claude-project-id"], "claude-project-id"),
     (["--model", "claude-user-id"], "claude-project-id")),
    ("REQ-026", c.check_degraded, (0, 1, "WARNING harness codex disabled: --json missing", 0),
     (1, 0, "", 0)),
    ("REQ-026", c.check_degraded, (0, 1, "codex disabled", 0), (0, 1, "codex disabled", 1)),
    ("REQ-027", c.check_doctor, ("claude: api key login — fix: claude auth login\npi: no MB — fix: install x",
                                 {"claude": ("login",), "pi": ("install",)}),
     ("claude: api key login\npi: broken", {"claude": ("login",), "pi": ("install",)})),
    ("REQ-028", c.check_observe, ("t-1", ["progress: OK"], (10, 20), "[t-1] OK", LEDGER, 2, SECRET, 0o600),
     ("t-1", [], (10, 10), "", LEDGER[:1], 2, SECRET, 0o644)),
    ("REQ-028", c.check_observe, ("t-1", ["progress: OK"], (10, 20), "[t-1] OK", LEDGER, 2, SECRET, 0o600),
     ("t-1", ["OK token=" + SECRET], (10, 20), "[t-1] OK", LEDGER, 2, SECRET, 0o600)),
]


@pytest.mark.parametrize("req,check,good,bad", CASES, ids=["%s-%s-%d" % (c[0], c[1].__name__, i)
                                                          for i, c in enumerate(CASES)])
def test_check_accepts_conforming_and_rejects_violating(req, check, good, bad):
    assert check(*good) == []
    found = check(*bad)
    assert found and all(v.startswith("CONTRACT VIOLATION ") for v in found)
    assert any(v.startswith("CONTRACT VIOLATION %s: " % req) for v in found)
