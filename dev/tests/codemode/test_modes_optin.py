"""optin mode (CM-PROMPT, AGR-103): codemode exists and is described, but the prompt does not push
the model into it. Plain fakes, no patches."""

import pytest
from cm_fakes import FakeContext

import codemode
from codemode import modes


@pytest.fixture
def plugged(hermes, monty, monkeypatch):
    import toolsets

    monkeypatch.setattr(toolsets, "_HERMES_CORE_TOOLS", list(toolsets._HERMES_CORE_TOOLS))
    ctx = FakeContext()
    yield ctx
    for callback in ctx.unload:
        callback()


def test_optin_is_a_known_mode_and_stays_active_without_the_hook():
    settings = modes.read_settings(FakeContext(settings={"mode": "optin"}).get_config)

    assert "optin" in modes.MODES
    assert (settings.mode, settings.problems) == ("optin", ())
    assert modes.active_mode(settings) == "optin"
    assert modes.doctor_lines(settings, current_defer=())[0] == "mode: optin"


def test_unknown_mode_still_falls_back_to_on():
    settings = modes.read_settings(FakeContext(settings={"mode": "always"}).get_config)

    assert settings.mode == "on" and settings.problems
    assert modes.active_mode(settings) == "on"


def test_optin_prompt_is_one_line_that_does_not_push():
    text = modes.prompt_section(bulk=True, mode="optin").strip()

    assert "\n" not in text and "codemode" in text
    assert "only when" in text and "bulk(" not in text
    assert modes.prompt_section(bulk=True, mode="on") == modes.prompt_section(bulk=True)


def test_registered_optin_keeps_the_tool_and_renders_the_one_line(plugged):
    plugged.settings["mode"] = "optin"
    codemode.register(plugged)

    rendered = plugged.sections[modes.SECTION_ID]({"session_id": "cm-optin-s"})

    assert "codemode" in plugged.tools and plugged.tools["codemode"]["schema"]["description"]
    assert rendered == modes.prompt_section(bulk=True, mode="optin")


def test_registered_default_mode_renders_the_full_rule(plugged):
    codemode.register(plugged)

    assert plugged.sections[modes.SECTION_ID]({"session_id": "cm-on-s"}) == modes.prompt_section(bulk=True)
