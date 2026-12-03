"""Harness profiles (REQ-004, REQ-005, REQ-025, REQ-026): plugin default → $HERMES_HOME/harness →
project `.hermes/harness` layers, model aliases, effort tables with nearest-higher fallback, limit
patterns and capability checks against the CLI's `--help` (fake CLIs replaying the recorded help)."""

import json
import logging
import os
import re
from pathlib import Path

import pytest
from hr_fakes import FIXTURES, FakeBin

from harnessrunner import profiles

STREAMS = FIXTURES / "streams"


def layer(base: Path, harness: str, text: str) -> None:
    base.mkdir(parents=True, exist_ok=True)
    (base / (harness + ".yaml")).write_text(text)


def user_layer(harness: str, text: str) -> None:
    layer(Path(os.environ["HERMES_HOME"]) / "harness", harness, text)


def fake_path(tmp_path, monkeypatch, name: str, **config) -> FakeBin:
    fakes = FakeBin(tmp_path / "bin")
    fakes.install(name, **config)
    monkeypatch.setenv("PATH", "%s:/usr/bin:/bin" % fakes.dir)
    return fakes


def test_project_layer_overrides_user_layer_overrides_plugin_default(tmp_path):
    project = tmp_path / "project"
    default = profiles.load_profile("claude-code", project)
    user_layer("claude-code", "models:\n  opus: claude-user-id\n")
    user = profiles.load_profile("claude-code", project)
    layer(project / ".hermes" / "harness", "claude-code", "models:\n  opus: claude-project-id\n")
    both = profiles.load_profile("claude-code", project)

    assert profiles.resolve_model(default, "opus") == "claude-opus-5-5"
    assert profiles.resolve_model(user, "opus") == "claude-user-id"
    assert profiles.resolve_model(both, "opus") == "claude-project-id"
    assert both.efforts == default.efforts and both.binary == "claude"


def test_a_layer_replaces_lists_and_removes_keys_set_to_null(tmp_path):
    project = tmp_path / "project"
    default = profiles.load_profile("codex")
    user_layer("codex", 'limits:\n  usage: ["quota gone"]\n')
    layer(project / ".hermes" / "harness", "codex", "efforts:\n  xhigh: null\n")

    profile = profiles.load_profile("codex", project)

    assert profile.limits["usage"] == ("quota gone",) and profile.limits["rate"] == default.limits["rate"]
    assert "xhigh" not in profile.efforts and profile.efforts["high"] == "high"


def test_model_aliases_resolve_and_full_ids_pass_through():
    claude, codex, pi = (profiles.load_profile(h) for h in ("claude-code", "codex", "pi"))

    assert profiles.resolve_model(claude, "opus") == "claude-opus-5-5"
    assert profiles.resolve_model(claude, "claude-sonnet-x") == "claude-sonnet-x"
    assert profiles.resolve_model(codex, "gpt-5.6-sol") == "gpt-5.6-sol"
    assert "/" in profiles.resolve_model(pi, "kimi") and "/" in profiles.resolve_model(pi, "glm")
    assert profiles.resolve_model(claude, None) is None


def test_a_supported_effort_maps_through_the_table_without_a_warning(caplog):
    choice = profiles.resolve_effort(profiles.load_profile("pi"), "high")

    assert (choice.value, choice.level, choice.warning) == ("high", "high", None)
    assert caplog.records == []


def test_a_missing_effort_level_becomes_the_nearest_higher_with_a_warning(caplog):
    user_layer("codex", "efforts:\n  high: e-high\n  xhigh: null\n  max: e-max\n")
    caplog.set_level(logging.WARNING)

    choice = profiles.resolve_effort(profiles.load_profile("codex"), "xhigh")

    assert (choice.value, choice.level) == ("e-max", "max")
    assert "xhigh" in choice.warning and "xhigh" in caplog.text and "codex" in caplog.text


def test_a_level_above_every_supported_one_uses_the_highest_with_a_warning():
    choice = profiles.resolve_effort(profiles.load_profile("codex"), "max")

    assert (choice.value, choice.level) == ("xhigh", "xhigh") and "max" in choice.warning


def test_an_unknown_effort_level_is_rejected():
    with pytest.raises(ValueError, match="turbo"):
        profiles.resolve_effort(profiles.load_profile("claude-code"), "turbo")


@pytest.mark.parametrize("harness,fake", [("claude-code", "claude"), ("codex", "codex"), ("pi", "pi")])
def test_the_installed_cli_help_satisfies_the_default_profile(tmp_path, monkeypatch, harness, fake):
    fake_path(tmp_path, monkeypatch, fake)
    profile = profiles.load_profile(harness)

    availability = profiles.check_capabilities(profile, profiles.read_help(profile))

    assert (availability.enabled, availability.fallbacks, availability.warnings) == (True, {}, ())


def test_a_removed_flag_disables_the_harness_with_a_warning(tmp_path, monkeypatch, caplog):
    fake_path(tmp_path, monkeypatch, "codex", help={"codex_exec": "Usage: codex exec [PROMPT]\n"})
    caplog.set_level(logging.WARNING)
    profile = profiles.load_profile("codex")

    availability = profiles.check_capabilities(profile, profiles.read_help(profile))

    assert availability.enabled is False
    assert "codex" in caplog.text and "--json" in " ".join(availability.warnings)


def test_a_missing_flag_with_a_documented_fallback_degrades_to_it(tmp_path, monkeypatch):
    help_page = (FIXTURES / "help" / "claude.txt").read_text()
    fake_path(tmp_path, monkeypatch, "claude", help={"claude": re.sub(r"--json-schema\b", "--xx", help_page)})
    profile = profiles.load_profile("claude-code")

    availability = profiles.check_capabilities(profile, profiles.read_help(profile))

    assert availability.enabled is True and availability.fallbacks == {"json_schema": "prompt"}
    assert "--json-schema" in availability.warnings[0]


def test_a_capability_removed_from_the_profile_degrades_or_disables(tmp_path, monkeypatch):
    fake_path(tmp_path, monkeypatch, "claude")
    user_layer("claude-code", "capabilities:\n  json_schema: null\n")
    degraded = profiles.load_profile("claude-code")
    user_layer("claude-code", "capabilities:\n  run: null\n")
    broken = profiles.load_profile("claude-code")

    assert profiles.check_capabilities(degraded, profiles.read_help(degraded)).fallbacks == {"json_schema": "prompt"}
    assert profiles.check_capabilities(broken, profiles.read_help(broken)).enabled is False


def test_a_harness_whose_binary_is_absent_is_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    profile = profiles.load_profile("claude-code")

    availability = profiles.check_capabilities(profile, profiles.read_help(profile))

    assert availability.enabled is False and "claude" in availability.warnings[0]


def last_error_text(path: Path) -> str:
    events = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    last = events[-1]
    return last.get("result") or last.get("message") or last.get("error", {}).get("message") or ""


@pytest.mark.parametrize("harness,fake", [("claude-code", "claude"), ("codex", "codex")])
def test_limit_patterns_classify_the_recorded_limit_messages(harness, fake):
    limits = profiles.load_profile(harness).limits
    usage, rate, normal = (last_error_text(STREAMS / fake / (n + ".jsonl"))
                           for n in ("usage_limit", "rate_limit_429", "normal"))

    def matches(kind, text):
        return any(re.search(p, text) for p in limits[kind])

    assert matches("usage", usage) and not matches("rate", usage)
    assert matches("rate", rate) and not matches("usage", rate)
    assert not matches("usage", normal) and not matches("rate", normal)
    assert any(re.search(p, usage) and re.search(p, usage).group("reset") for p in limits["reset"])


def test_a_paid_api_allowlist_outside_pi_is_rejected():
    user_layer("claude-code", "paid_api_allowlist:\n  - anthropic\n")

    with pytest.raises(ValueError, match="paid_api_allowlist"):
        profiles.load_profile("claude-code")


def test_a_malformed_layer_is_rejected_with_its_path(tmp_path):
    user_layer("codex", "- not\n- a mapping\n")

    with pytest.raises(ValueError, match="codex.yaml"):
        profiles.load_profile("codex")


def test_a_fallback_chain_entry_must_name_a_known_harness():
    user_layer("codex", 'fallback_chain:\n  - "gemini:pro"\n')

    with pytest.raises(ValueError, match="gemini:pro"):
        profiles.load_profile("codex")
