"""The "do it yourself" lift for a local session (REQ-003): stock passes ``sender_id=agent._user_id``, and cli, tui
and oneshot sessions carry ``uid:<n>`` (sid: for a desktop owner), so a local principal is the user; a gateway
sender (a chat id) is not."""

import pytest

EDIT = {"path": "README.md", "content": "x"}
TEXT = "do it yourself: fix the README"


@pytest.fixture
def enforcer(hermes, isolated_home, tmp_path):
    from subagents.enforce import CallerMap, Enforcer
    from subagents.registry import Registry

    project = tmp_path / "project"
    project.mkdir()
    return Enforcer(Registry(project, hermes_home=isolated_home, home=isolated_home.parent), CallerMap(), "balanced")


def _lifted(enforcer, platform, sender):
    enforcer.pre_llm_call(session_id="main", user_message=TEXT, turn_id="t1", platform=platform, sender_id=sender,
                          conversation_history=[{"role": "user", "content": TEXT}])
    return enforcer.pre_tool_call("write_file", EDIT, "main", "t1") is None


@pytest.mark.parametrize("sender", ["uid:502", "sid:7f3a", ""])
@pytest.mark.parametrize("platform", ["cli", "tui"])  # `hermes -z` runs as platform=cli (SMOKE-DIAG-20261123)
def test_a_local_sender_asking_to_do_it_itself_lifts_the_restriction(enforcer, platform, sender):
    assert _lifted(enforcer, platform, sender)


@pytest.mark.parametrize("platform,sender", [("telegram", "12345678"), ("cli", "12345678"), ("cli", "bot:x"),
                                             ("telegram", "uid:502"), ("webhook", "")])
def test_a_gateway_sender_never_lifts_the_restriction(enforcer, platform, sender):
    assert not _lifted(enforcer, platform, sender)
