"""Agent definition registry (REQ-008..011): Claude Code agent files from six sources, first match
by name winning, malformed definitions refusing their name, unknown fields warned, unknown names refused
with the closest matches. Fixture folders live in fixtures/agents and are copied into the test's tmp tree."""

import logging
import os
import re
import shutil
from pathlib import Path

import pytest

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "agents"
REAL_RENDER = Path(os.path.expanduser("~")) / ".claude" / "skills" / "memory-bank" / "scripts" / "mb-agent-render.py"


@pytest.fixture
def layout(tmp_path, isolated_home, monkeypatch):
    """Project, HERMES_HOME, ~ and a Memory Bank skill root filled from the fixture folders."""
    assert REAL_RENDER.is_file(), "prerequisite missing: the Memory Bank renderer %s" % REAL_RENDER
    project = tmp_path / "project"
    skills = tmp_path / "skills"
    targets = {"project-hermes": project / ".hermes" / "agents", "project-claude": project / ".claude" / "agents",
               "hermes-home": isolated_home / "agents", "home-claude": isolated_home.parent / ".claude" / "agents",
               "memory-bank": skills}
    for name, target in targets.items():
        shutil.copytree(FIXTURES / name, target)
    (skills / "scripts").mkdir()
    shutil.copy(REAL_RENDER, skills / "scripts" / "mb-agent-render.py")
    monkeypatch.setenv("MB_SKILLS_ROOT", str(skills))
    return targets


def registry(layout):
    from subagents.registry import Registry

    return Registry(layout["project-hermes"].parents[1])


def warnings_of(caplog) -> str:
    return "\n".join(r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING)


@pytest.mark.parametrize("name,origin", [
    ("alpha", "project .hermes"), ("beta", "project .claude"), ("gamma", "HERMES_HOME"), ("delta", "~/.claude"),
    ("mb-reviewer", "~/.claude"), ("Explore", "HERMES_HOME"),
])
def test_lookup_takes_the_first_source_that_defines_the_name(layout, name, origin):
    agent = registry(layout).find(name)
    assert origin in agent.body
    assert agent.source.parent == layout[{"project .hermes": "project-hermes", "project .claude": "project-claude",
                                          "HERMES_HOME": "hermes-home", "~/.claude": "home-claude"}[origin]]


def test_memory_bank_agent_is_rendered_when_no_file_overrides_it(layout):
    agent = registry(layout).find("mb-planner")
    assert "PLANNER own body" in agent.body and "CORE PARTIAL discipline" in agent.body
    assert agent.effort == "medium" and agent.source == layout["memory-bank"] / "agents" / "mb-planner.md"


def test_memory_bank_partials_are_not_agent_types(layout):
    from subagents.registry import UnknownAgentType

    with pytest.raises(UnknownAgentType):
        registry(layout).find("sa-core-partial")


def test_a_dangling_link_in_the_memory_bank_agents_folder_breaks_no_other_agent(layout):
    (layout["memory-bank"] / "agents" / "mb-gone.md").symlink_to(layout["memory-bank"] / "agents" / "missing.md")
    reg = registry(layout)

    assert "CORE PARTIAL discipline" in reg.find("mb-planner").body
    assert "mb-planner" in reg.names() and "mb-gone" not in reg.names()


@pytest.mark.parametrize("name", ["general-purpose", "Explore", "Plan", "verifier"])
def test_built_in_types_exist_without_any_agent_file(isolated_home, tmp_path, name):
    from subagents.registry import Registry

    agent = Registry(tmp_path / "empty-project").find(name)
    assert agent.name == name and agent.description
    assert (agent.tools is None) == (name == "general-purpose")
    assert agent.may_spawn == (name == "general-purpose")



def test_a_world_writable_project_folder_is_used_on_a_single_user_workstation(layout):
    layout["project-claude"].chmod(0o777)
    try:
        agent = registry(layout).find("critic")
    finally:
        layout["project-claude"].chmod(0o755)
    assert agent.body.startswith("CRITIC") and agent.source.parent == layout["project-claude"]


def test_unknown_frontmatter_field_is_warned_and_ignored(layout, caplog):
    with caplog.at_level(logging.WARNING):
        agent = registry(layout).find("scribe")
    assert agent.body.strip() == "SCRIBE body"
    warned = warnings_of(caplog)
    assert "colour" in warned and "scribe" in warned and not re.search(r"\bcolor\b", warned)


def test_claude_code_fields_are_parsed_into_the_definition(layout):
    reviewer = registry(layout).find("mb-reviewer")
    assert reviewer.tools == frozenset({"terminal", "read_file", "search_files"})
    assert reviewer.disallowed == frozenset({"write_file", "patch"})
    assert (reviewer.model, reviewer.effort, reviewer.background, reviewer.may_spawn) == ("opus", "high", True, False)
    boss = registry(layout).find("boss")
    assert boss.tools == frozenset({"read_file", "delegate_task"}) and boss.may_spawn is True
    alpha = registry(layout).find("alpha")
    assert alpha.tools is None and alpha.may_spawn and alpha.disallowed == frozenset()
    assert (alpha.model, alpha.effort, alpha.background) == (None, None, False)


def test_unknown_name_is_refused_with_the_closest_known_types(layout):
    from subagents.registry import UnknownAgentType

    with pytest.raises(UnknownAgentType) as refused:
        registry(layout).find("mb-reviwer")
    assert refused.value.suggestions[0] == "mb-reviewer"
    assert "mb-reviwer" in str(refused.value) and "mb-reviewer" in str(refused.value)



# Astra review round 2 (registry.py:275): an explicit blank permission field is no tools, never all tools; a
# higher-priority definition with malformed permissions refuses its type instead of falling through.

@pytest.mark.parametrize("value", ["", "null", "~"])
def test_an_explicit_blank_or_null_tools_field_grants_no_tools(layout, value):
    (layout["project-hermes"] / "blank.md").write_text("---\nname: blank\ntools: %s\n---\nB\n" % value)

    agent = registry(layout).find("blank")

    assert agent.tools == frozenset() and not agent.may_spawn


def test_a_malformed_higher_priority_definition_refuses_its_type(layout):
    from subagents.registry import UnknownAgentType

    (layout["home-claude"] / "wide.md").write_text("---\nname: wide\n---\nWIDE\n")
    (layout["project-hermes"] / "wide.md").write_text("---\nname: wide\ntools: {read: 1}\n---\nNARROW\n")

    with pytest.raises(UnknownAgentType, match="malformed"):
        registry(layout).find("wide")


def test_a_changed_compose_partial_is_rendered_again(layout):
    partial = layout["memory-bank"] / "agents" / "sa-core-partial.md"
    reg = registry(layout)
    assert "CORE PARTIAL discipline" in reg.find("mb-planner").body

    partial.write_text(partial.read_text().replace("CORE PARTIAL discipline", "NEW PARTIAL RULES"))

    assert "NEW PARTIAL RULES" in reg.find("mb-planner").body
