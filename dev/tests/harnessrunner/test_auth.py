"""Child environment and login checks (REQ-007, REQ-008, REQ-009, REQ-010) against fake CLIs that
answer `claude auth status`, `codex login status` and `pi auth check` like the installed ones."""

import logging
import os
from pathlib import Path

import pytest
from hr_fakes import FakeBin

from harnessrunner import auth, profiles

KEYS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY")


@pytest.fixture
def fakes(tmp_path, monkeypatch):
    bin_dir = FakeBin(tmp_path / "bin")
    monkeypatch.setenv("PATH", "%s:/usr/bin:/bin" % bin_dir.dir)
    for key in KEYS:
        monkeypatch.setenv(key, "sk-test-" + key.lower())
    return bin_dir


def user_layer(harness: str, text: str) -> None:
    base = Path(os.environ["HERMES_HOME"]) / "harness"
    base.mkdir(parents=True, exist_ok=True)
    (base / (harness + ".yaml")).write_text(text)


def login(harness: str, model: str | None, mb_path: Path):
    return auth.check_login(profiles.load_profile(harness), model, auth.child_env(harness, mb_path))


def test_child_env_keeps_the_allowlist_and_drops_api_keys(tmp_path):
    base = {"PATH": "/bin", "HOME": "/h", "LANG": "C.UTF-8", "LC_ALL": "C", "CODEX_HOME": "/h/.codex",
            "CLAUDE_CONFIG_DIR": "/h/.claude", "SOME_TOKEN": "x", **{k: "sk-x" for k in KEYS}}

    env = auth.child_env("codex", tmp_path / ".memory-bank", base)

    assert env == {"PATH": "/bin", "HOME": "/h", "LANG": "C.UTF-8", "LC_ALL": "C", "CODEX_HOME": "/h/.codex",
                   "MB_PATH": str(tmp_path / ".memory-bank")}


def test_child_env_refuses_a_relative_mb_path():
    with pytest.raises(ValueError, match="MB_PATH"):
        auth.child_env("claude-code", Path("relative/bank"), {"PATH": "/bin"})


def test_claude_status_is_read_from_stdout_while_stderr_carries_a_warning(fakes, tmp_path):
    fakes.install("claude", auth_stderr="Warning: a newer Claude Code is available\n")

    decision = login("claude-code", "claude-opus-5-5", tmp_path)

    assert (decision.start, decision.auth_method) == (True, "claude.ai")


def test_claude_on_its_subscription_is_checked_with_the_scrubbed_env(fakes, tmp_path):
    fakes.install("claude")

    decision = login("claude-code", "claude-opus-5-5", tmp_path)

    [probe] = fakes.log("claude")
    assert probe["argv"] == ["auth", "status"]
    assert not set(KEYS) & set(probe["env"]) and probe["env"]["MB_PATH"] == str(tmp_path)
    assert (decision.start, decision.auth_method) == (True, "claude.ai")


@pytest.mark.parametrize("status", [{"loggedIn": True, "authMethod": "apiKey"}, {"loggedIn": False}])
def test_claude_without_a_subscription_login_is_refused_with_the_fallback_chain(fakes, tmp_path, status):
    fakes.install("claude", auth=status)
    user_layer("claude-code", 'fallback_chain:\n  - "codex:gpt-5.6-sol"\n')

    decision = login("claude-code", None, tmp_path)

    assert decision.start is False and decision.fallback == ("codex:gpt-5.6-sol",)
    assert "claude.ai" in decision.reason and "claude auth login" in decision.reason


def test_codex_on_chatgpt_is_accepted_with_its_auth_method(fakes, tmp_path):
    fakes.install("codex")

    decision = login("codex", "gpt-5.6-sol", tmp_path)

    assert (decision.start, decision.auth_method) == (True, "chatgpt")
    assert fakes.log("codex")[0]["argv"] == ["login", "status"]


def test_codex_on_an_api_key_is_refused_and_the_key_is_never_logged(fakes, tmp_path, caplog):
    secret = "sk-proj-SECRETSECRET1234"
    fakes.install("codex", auth="Logged in using an API key - " + secret)
    caplog.set_level(logging.DEBUG)

    decision = login("codex", "gpt-5.6-sol", tmp_path)

    assert decision.start is False and "ChatGPT" in decision.reason
    assert secret not in repr(decision) and secret not in caplog.text


def test_pi_on_an_allowlisted_paid_provider_runs_and_is_recorded_as_api(fakes, tmp_path):
    fakes.install("pi")
    user_layer("pi", "paid_api_allowlist:\n  - deepseek\n")

    decision = login("pi", "deepseek/deepseek-chat", tmp_path)

    assert (decision.start, decision.auth_method) == (True, "api")
    argv = fakes.log("pi")[0]["argv"]
    assert argv[:2] == ["auth", "check"] and argv[argv.index("--provider") + 1] == "deepseek"
    assert "--json" in argv and "--credentials" not in argv


def test_pi_on_an_unlisted_paid_provider_is_refused_without_a_probe(fakes, tmp_path):
    fakes.install("pi")
    user_layer("pi", "paid_api_allowlist:\n  - deepseek\n")

    decision = login("pi", "moonshot/kimi-k2", tmp_path)

    assert decision.start is False and "paid_api_allowlist" in decision.reason
    assert fakes.log("pi") == []


def test_pi_on_an_allowlisted_provider_that_is_not_ready_is_refused(fakes, tmp_path):
    fakes.install("pi", auth={"deepseek": {"status": "not_ready", "reason": "credentials_not_configured"}})
    user_layer("pi", "paid_api_allowlist:\n  - deepseek\n")

    decision = login("pi", "deepseek/deepseek-chat", tmp_path)

    assert decision.start is False and "credentials_not_configured" in decision.reason


def test_a_harness_that_is_not_installed_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))

    decision = login("claude-code", None, tmp_path)

    assert decision.start is False and "not installed" in decision.reason


@pytest.mark.parametrize("harness, name, config", [
    ("claude-code", "claude", {"auth_rc": 1}),
    ("codex", "codex", {"auth_rc": 1}),
    ("pi", "pi", {"auth_rc": 1}),
], ids=["claude", "codex", "pi"])
def test_a_status_probe_that_exits_non_zero_refuses_even_with_success_looking_output(fakes, tmp_path, harness,
                                                                                    name, config):
    user_layer("pi", "paid_api_allowlist: [kimi]\n")
    fakes.install(name, **config)

    decision = login(harness, "kimi/k2" if harness == "pi" else None, tmp_path)

    assert decision.start is False and decision.reason


@pytest.mark.parametrize("harness, name, answer", [
    ("claude-code", "claude", ["claude.ai"]),
    ("pi", "pi", {"kimi": ["ready"]}),
    ("codex", "codex", "Error: not Logged in using ChatGPT"),
], ids=["claude-list", "pi-list", "codex-phrase-inside-another-line"])
def test_a_status_of_the_wrong_shape_refuses_without_raising(fakes, tmp_path, harness, name, answer):
    user_layer("pi", "paid_api_allowlist: [kimi]\n")
    fakes.install(name, auth=answer)

    decision = login(harness, "kimi/k2" if harness == "pi" else None, tmp_path)

    assert decision.start is False and decision.reason


@pytest.mark.parametrize("status", ["Logged in using ChatGPT\nLogged in using an API key - sk-x",
                                    "Logged in using ChatGPT\nNot logged in"], ids=["two-methods", "not-logged-in"])
def test_codex_with_conflicting_status_lines_is_refused(fakes, tmp_path, status):
    fakes.install("codex", auth=status)

    decision = login("codex", "gpt-5.6-sol", tmp_path)

    assert decision.start is False and "ChatGPT" in decision.reason


def test_codex_on_chatgpt_with_an_unrelated_notice_is_accepted(fakes, tmp_path):
    fakes.install("codex", auth="WARNING: a newer codex is available\nLogged in using ChatGPT")

    assert login("codex", "gpt-5.6-sol", tmp_path).start is True


def test_pi_oauth_subscription_runs_without_a_paid_provider(fakes, tmp_path):
    user_layer(
        "pi",
        "oauth_allowlist: [openai]\n"
        "paid_api_allowlist: []\n"
        "fallback_chain: []\n",
    )
    fakes.install(
        "pi",
        auth={
            "openai": {
                "status": "ready",
                "provider": "openai",
                "authType": "oauth",
            }
        },
    )

    decision = login("pi", "openai/gpt-6.2-sol", tmp_path)

    assert decision.start is True, "an allowlisted OAuth subscription should be admitted"
    assert decision.auth_method == "oauth"
    assert decision.fallback == ()

    records = fakes.log("pi")
    auth_checks = [
        record
        for record in records
        if "auth" in record["argv"] and "check" in record["argv"]
    ]
    assert len(auth_checks) == 1, "expected exactly one auth status probe"
    assert "--no-refresh" in auth_checks[0]["argv"]
    assert not any("--credentials" in record["argv"] for record in records), (
        "OAuth subscription must not authorize a paid API"
    )


@pytest.mark.parametrize(
    "status",
    [
        pytest.param(
            {
                "status": "ready",
                "provider": "openai",
                "authType": "api_key",
            },
            id="api-key",
        ),
        pytest.param(
            {
                "status": "ready",
                "provider": "openai",
            },
            id="missing-auth-type",
        ),
        pytest.param(
            {
                "status": "ready",
                "provider": "anthropic",
                "authType": "oauth",
            },
            id="provider-mismatch",
        ),
        pytest.param(
            {
                "status": "not_ready",
                "provider": "openai",
                "reason": "credential expired",
            },
            id="not-ready",
        ),
    ],
)
def test_pi_oauth_only_profile_refuses_wrong_or_unavailable_credential(
    fakes, tmp_path, status
):
    user_layer(
        "pi",
        "oauth_allowlist: [openai]\n"
        "paid_api_allowlist: []\n"
        "fallback_chain: []\n",
    )
    fakes.install("pi", auth={"openai": status})

    decision = login("pi", "openai/gpt-6.2-sol", tmp_path)

    assert decision.start is False, "OAuth-only policy must refuse this credential"
    assert decision.fallback == ()

    records = fakes.log("pi")
    probes = [
        record
        for record in records
        if "auth" in record["argv"] and "check" in record["argv"]
    ]
    assert len(probes) == 1, "expected exactly one auth status probe"
    assert not any("--credentials" in record["argv"] for record in records), (
        "OAuth-only policy must not probe a paid API credential"
    )
