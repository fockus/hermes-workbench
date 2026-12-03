"""The call-time SDK types each tool with the schema Hermes would serve the calling agent (Astra
review round 2, major sdk.py:254): looked up for that agent's enabled and disabled toolsets, and
without the side effect of stock ``get_tool_definitions`` on ``model_tools._last_resolved_tool_names``
(the default tool list standalone execute_code falls back on). Real Hermes registry and rewriters.
"""

import pytest


@pytest.fixture
def dynamic(fake_tools, monkeypatch):
    import model_tools

    fake_tools.add("cm_dyn", lambda a: {"ok": 1}, description="Dynamic tool.")
    fake_tools.toolset = "cm-other"
    fake_tools.add("cm_other", lambda a: {"ok": 2}, description="Another tool.")

    def rewrite(td, available):  # a session-dependent description, as stock rewriters write them
        if "cm_other" not in available:
            return td
        fn = td["function"]
        return model_tools._fn_def({**fn, "description": fn["description"] + " Pairs with cm_other."})

    monkeypatch.setitem(model_tools._DYNAMIC_SCHEMA_REWRITERS, "cm_dyn", rewrite)
    return fake_tools


def test_the_served_schema_is_the_one_for_the_agents_own_toolsets(dynamic):
    from codemode import sdk

    restricted = sdk.session_sdk(frozenset({"cm_dyn"}), toolsets=(["cm-fake"], None)).resolve("tools.cm_dyn")
    unrestricted = sdk.session_sdk(toolsets=(None, None)).resolve("tools.cm_dyn")

    assert "cm_other" not in restricted.stub
    assert "Pairs with cm_other." in unrestricted.stub


def test_building_a_restricted_sdk_keeps_the_stock_fallback_tool_list(dynamic, monkeypatch):
    import model_tools

    from codemode import sdk

    monkeypatch.setattr(model_tools, "_last_resolved_tool_names", ["terminal", "read_file"])
    sdk.session_sdk(frozenset({"cm_dyn"}), toolsets=(["cm-fake"], None))
    sdk.session_sdk(frozenset({"cm_dyn"}), toolsets=(["cm-fake"], None))  # a memo hit as well

    assert model_tools._last_resolved_tool_names == ["terminal", "read_file"]
