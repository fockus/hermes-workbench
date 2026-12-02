import importlib.util

import pytest

from harnessrunner import guard, profiles

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("hermes_yaml") is None, reason="legacy Hermes YAML parser"
)


def test_harness_profile_rejects_duplicate_oauth_policy(isolated_home):
    directory = isolated_home / ".hermes" / "harness"
    directory.mkdir()
    profile = directory / "pi.yaml"
    profile.write_text("oauth_allowlist: [openai]\npaid_api_allowlist: []\n")
    assert profiles.load_profile("pi").oauth_allowlist == ("openai",)

    with profile.open("a") as stream:
        stream.write("oauth_allowlist: [anthropic]\n")

    with pytest.raises(ValueError, match="is not valid YAML"):
        profiles.load_profile("pi")


def test_guard_policy_rejects_duplicate_protected_paths(tmp_path):
    policy = tmp_path / "pipeline.yaml"
    policy.write_text("protected_paths: ['private/*.png', 'docs/on']\n")
    assert guard.protected_paths(tmp_path) == (*guard.SECRETS, "private/*.png", "docs/on")

    with policy.open("a") as stream:
        stream.write("protected_paths: []\n")

    with pytest.raises(guard.PolicyError, match="is not valid YAML"):
        guard.protected_paths(tmp_path)
