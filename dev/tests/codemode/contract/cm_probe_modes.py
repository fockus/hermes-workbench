"""Observations for REQ-020..REQ-022 and REQ-026 (prompt rule, on mode, exposure map, stable description)."""

from __future__ import annotations

from cm_contract_bench import bench, plugin
from cm_contract_support import value

EXPOSURE = {"web_extract": "code", "x_search": "hidden", "web_search": "direct", "image_generate": "deferred"}


def _names(b) -> list[str]:
    return sorted(e.name for e in b.registry.get_all_entries())


def observe_req_020(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        ctx = plugin(b, "REQ-020")
        return {"sections": ctx.rendered_sections()}


def observe_req_021(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        (b.env.hermes_home / "config.yaml").write_text("tools:\n  tool_search:\n    defer: [web_extract]\n")
        before = _names(b)
        ctx = plugin(b, "REQ-021", install=True)
        all_tools = value(ctx.run("ALL_TOOLS", "cm-s21"))
        import model_tools

        assembled = [d["function"]["name"] for d in model_tools.get_tool_definitions(quiet_mode=False)]
        return {"doctor": ctx.cli_run("doctor"), "registered": list(ctx.tools), "registry_before": before,
                "registry_after": _names(b), "all_tools": all_tools, "deferred_tool": "web_extract",
                "assembled": assembled}


def observe_req_022(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        config = b.env.hermes_home / "config.yaml"
        config.write_text("model:\n  default: contract\n")
        before = config.read_bytes()
        ctx = plugin(b, "REQ-022", settings={"exposure": dict(EXPOSURE)})
        doctor = ctx.cli_run("doctor")
        all_tools = value(ctx.run("ALL_TOOLS", "cm-s22"))
        return {"doctor": doctor, "defer_expected": ["web_extract", "x_search", "image_generate"],
                "not_deferred": ["web_search"], "config_before": before, "config_after": config.read_bytes(),
                "all_tools": all_tools, "code_tool": "web_extract"}


def observe_req_026(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        ctx = plugin(b, "REQ-026")
        ctx.run("1", "cm-s26")
        before = ctx.description()
        b.add("mcp_linear_new_tool", lambda a: {"fresh": 26}, toolset="mcp-linear",
              description="Arrived when the linear MCP server connected mid-session.")
        after_mcp = ctx.description()
        out = ctx.run('r = await mcp.linear.new_tool()\nr["fresh"]', "cm-s26")
        search = value(ctx.run('search_tools("new_tool")', "cm-s26"))
        return {"before": before, "after_mcp": after_mcp, "after_run": ctx.description(), "new_tool_out": out,
                "new_tool_expected": 26, "new_tool": "mcp.linear.new_tool", "search": search}
