"""Definitions under the trusted-workstation posture (AGR-022, AGR-025; REQ-008/009): a malformed or odd
higher-priority entry is skipped with a warning and refuses its name rather than falling through; project definitions
win by name, as in Claude Code, built-in types included."""

import pytest

DEF = "---\nname: %s\ndescription: d\n%s---\n%s\n"


@pytest.fixture
def tree(tmp_path, isolated_home):
    project = tmp_path / "project"
    folders = {"project": project / ".claude" / "agents", "home": isolated_home.parent / ".claude" / "agents"}
    for folder in folders.values():
        folder.mkdir(parents=True)
    return project, folders


def _registry(tree, isolated_home):
    from subagents.registry import Registry

    return Registry(tree[0], hermes_home=isolated_home, home=isolated_home.parent)




def test_a_crlf_restrictive_project_definition_wins_over_a_broad_user_one(tree, isolated_home):
    (tree[1]["home"] / "x.md").write_text(DEF % ("x", "", "BROAD"))
    (tree[1]["project"] / "x.md").write_bytes((DEF % ("x", "tools: Read\n", "NARROW")).replace("\n", "\r\n").encode())

    agent = _registry(tree, isolated_home).find("x")

    assert agent.tools == frozenset({"read_file"}) and "NARROW" in agent.body


def test_an_unclosed_frontmatter_refuses_the_name_instead_of_falling_through(tree, isolated_home):
    from subagents.registry import UnknownAgentType

    (tree[1]["home"] / "x.md").write_text(DEF % ("x", "", "BROAD"))
    (tree[1]["project"] / "x.md").write_text("---\nname: x\ntools: Read\nNARROW, the closing line is missing\n")

    with pytest.raises(UnknownAgentType, match="refused"):
        _registry(tree, isolated_home).find("x")


def test_a_directory_named_like_a_definition_refuses_that_name(tree, isolated_home):
    from subagents.registry import UnknownAgentType

    (tree[1]["home"] / "x.md").write_text(DEF % ("x", "", "BROAD"))
    (tree[1]["project"] / "x.md").mkdir()

    with pytest.raises(UnknownAgentType, match="refused"):
        _registry(tree, isolated_home).find("x")


def test_a_frontmatter_without_a_name_refuses_the_file_stem_with_a_warning(tree, isolated_home, caplog):
    from subagents.registry import UnknownAgentType

    (tree[1]["home"] / "x.md").write_text(DEF % ("x", "", "BROAD"))
    (tree[1]["project"] / "x.md").write_text("---\ndescription: no name\ntools: Read\n---\nNARROW\n")

    with pytest.raises(UnknownAgentType, match="refused"):
        _registry(tree, isolated_home).find("x")
    assert "x.md" in caplog.text


def test_a_project_definition_may_shadow_a_built_in_type(tree, isolated_home):
    (tree[1]["project"] / "Explore.md").write_text(DEF % ("Explore", "tools: Read\n", "PROJECT EXPLORE"))

    agent = _registry(tree, isolated_home).find("Explore")

    assert "PROJECT EXPLORE" in agent.body and agent.tools == frozenset({"read_file"})
